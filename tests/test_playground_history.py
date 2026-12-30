import json
import unittest
from contextlib import closing
from unittest.mock import patch
from uuid import uuid4

import test_chat
from app.api.v1.playground import get_playground_service
from app.schemas.playground import PlaygroundModel
from app.services.playground import PlaygroundService
from app.services.generation import GenerationService
from app.services.documents import DocumentError


class PlaygroundHistoryTests(unittest.TestCase):
    def setUp(self):
        test_chat.ChatTests.setUp(self)
        self.playground = PlaygroundService(self.settings)
        self.client.app.dependency_overrides[get_playground_service] = lambda: self.playground
        self.path = f'/api/v1/projects/{self.project}/playground'
        self.local = PlaygroundModel(
            id='local:chat', name='chat', model='chat', provider='ollama', source='installed'
        )
        installed = patch.object(self.playground, 'installed_models', return_value=[self.local])
        installed.start()
        self.addCleanup(installed.stop)
        self.payload = dict(
            model_id=self.local.id,
            question='How much vacation?',
            service_id=self.service_id,
            index_ids=[self.index.id],
            instructions='Be concise',
            max_output_tokens=512,
            client_request_id=str(uuid4()),
        )

    def ask(self, **changes):
        return self.client.post(
            self.path + '/responses', headers=self.actor, json=self.payload | changes
        )

    def history(self, headers=None):
        return self.client.get(self.path + '/history', headers=headers or self.actor)

    def detail(self, id, headers=None):
        return self.client.get(self.path + '/history/' + id, headers=headers or self.actor)

    def test_rag_answer_persists_settings_and_citations_across_instances(self):
        with patch.object(
            GenerationService, 'generate_local', return_value='Vacation is 20 days [1].'
        ) as generate:
            response = self.ask()
        self.assertEqual(response.status_code, 200, response.text)
        answer = response.json()
        self.assertEqual(answer['citations'][0]['document_id'], self.doc.id)
        prompt = json.loads(generate.call_args.args[2])
        self.assertIn('Vacation is 20 days.', prompt['sources'][0]['content'])
        self.assertEqual(answer['index_ids'], [self.index.id])
        self.assertEqual(answer['instructions'], 'Be concise')
        self.playground = PlaygroundService(self.settings)
        self.assertEqual(self.history().json()[0]['id'], answer['id'])
        self.assertEqual(self.detail(answer['id']).json()['answer'], answer['answer'])
        with closing(self.playground.connect()) as connection:
            saved = connection.execute('SELECT citations FROM playground_history').fetchone()[0]
            self.assertNotIn('Vacation is', saved)

    def test_duplicate_request_does_not_regenerate_or_duplicate_history(self):
        with patch.object(
            GenerationService, 'generate_local', return_value='20 days [1].'
        ) as generate:
            first, second = self.ask(), self.ask()
        self.assertEqual(first.status_code, 200, first.text)
        self.assertEqual(first.json()['id'], second.json()['id'])
        self.assertEqual(generate.call_count, 1)
        self.assertEqual(len(self.history().json()), 1)
        self.assertEqual(self.ask(question='Changed').status_code, 409)

    def test_history_owner_and_project_isolation(self):
        with patch.object(GenerationService, 'generate_local', return_value='20 days [1].'):
            result = self.ask().json()
        other = {'X-User-Email': 'member@example.com'}
        self.assertEqual(self.history(other).json(), [])
        self.assertEqual(self.detail(result['id'], other).status_code, 404)
        self.assertEqual(
            self.client.get(
                f'/api/v1/projects/{uuid4()}/playground/history/{result["id"]}', headers=self.actor
            ).status_code,
            404,
        )

    def test_service_revocation_blocks_detail_and_excludes_history(self):
        with patch.object(GenerationService, 'generate_local', return_value='20 days [1].'):
            result = self.ask().json()
        with closing(self.playground.connect()) as connection, connection:
            connection.execute(
                "UPDATE service_settings SET members = '[]' WHERE id = ?", (self.service_id,)
            )
        with patch.object(self.playground, 'require_project'):
            self.assertEqual(self.history().json(), [])
            self.assertEqual(self.detail(result['id']).status_code, 403)

    def test_source_deletion_masks_answer_and_source_body(self):
        with patch.object(GenerationService, 'generate_local', return_value='20 days [1].'):
            result = self.ask().json()
        with closing(self.playground.connect()) as connection, connection:
            connection.execute('DELETE FROM documents WHERE id = ?', (self.doc.id,))
        detail = self.detail(result['id']).json()
        self.assertEqual(detail['status'], 'unavailable')
        self.assertNotIn('20 days', detail['answer'])
        self.assertEqual(detail['citations'][0]['content'], '')

    def test_invalid_index_scope_and_missing_pair_prevent_generation(self):
        with patch.object(GenerationService, 'generate_local') as generate:
            for changes in [
                dict(index_ids=[str(uuid4())]),
                dict(index_ids=[]),
                dict(service_id=None),
                dict(service_id=str(uuid4())),
            ]:
                self.assertIn(self.ask(**changes).status_code, [404, 422])
            generate.assert_not_called()
        self.assertEqual(self.history().json(), [])

    def test_no_sources_is_saved_without_generation(self):
        with closing(self.playground.connect()) as connection, connection:
            connection.execute('DELETE FROM documents WHERE id = ?', (self.doc.id,))
        with patch.object(GenerationService, 'generate_local') as generate:
            response = self.ask()
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json()['status'], 'no_sources')
        generate.assert_not_called()
        self.assertEqual(len(self.history().json()), 1)

    def test_failure_saved_and_retry_reuses_record(self):
        with patch.object(
            GenerationService, 'generate_local', side_effect=DocumentError(503, 'Model unavailable')
        ):
            self.assertEqual(self.ask().status_code, 503)
        previous = self.history().json()[0]
        self.assertEqual(previous['status'], 'failed')
        with patch.object(GenerationService, 'generate_local', return_value='20 days [1].'):
            retry = self.ask()
        self.assertEqual(retry.status_code, 200, retry.text)
        self.assertEqual(retry.json()['id'], previous['id'])
        self.assertEqual(len(self.history().json()), 1)

    def test_direct_question_also_persists_without_search(self):
        with patch.object(GenerationService, 'generate_local', return_value='Hello'), patch.object(
            self.chat.__class__, 'search'
        ) as search:
            response = self.ask(service_id=None, index_ids=[])
        self.assertEqual(response.status_code, 200, response.text)
        search.assert_not_called()
        self.assertEqual(response.json()['citations'], [])
        self.assertEqual(self.detail(response.json()['id']).json()['answer'], 'Hello')

    def test_inflight_duplicate_is_rejected(self):
        def generate(*args):
            self.assertEqual(self.ask().status_code, 409)
            return '20 days [1].'

        with patch.object(GenerationService, 'generate_local', side_effect=generate):
            self.assertEqual(self.ask().status_code, 200)


if __name__ == '__main__':
    unittest.main()
