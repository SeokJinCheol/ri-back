import tempfile
import json
import unittest
from contextlib import closing
from pathlib import Path
from unittest.mock import patch
from uuid import uuid4

import httpx
from fastapi.testclient import TestClient

from app.api.v1.playground import get_playground_service
from app.core.config import Settings
from app.main import create_app
from app.schemas.models import ModelWrite
from app.schemas.playground import PlaygroundModel
from app.schemas.projects import ProjectCreate, ProjectMember
from app.services.documents import DocumentError, DocumentService
from app.services.generation import GenerationService
from app.services.models import ModelService
from app.services.playground import PlaygroundService
from app.services.projects import ProjectService


class PlaygroundTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.settings = Settings(_env_file=None, document_db_path=Path(temp.name) / 'test.db')
        self.service = PlaygroundService(self.settings)
        self.project = (
            ProjectService(self.settings)
            .create_project(
                ProjectCreate(name='Test'), ProjectMember(name='Admin', email='admin@example.com')
            )
            .id
        )
        self.actor = {'X-User-Email': 'admin@example.com'}
        self.models = ModelService(self.settings)
        self.registered = self.models.save(
            self.project,
            ModelWrite(
                name='Chat', provider='ollama', model='registered-chat', purpose='generation'
            ),
        )
        self.embed = self.models.save(
            self.project, ModelWrite(name='Embed', provider='ollama', model='embeddinggemma')
        )
        self.local = PlaygroundModel(
            id='local:qwen2.5:7b',
            name='qwen2.5:7b',
            model='qwen2.5:7b',
            provider='ollama',
            source='installed',
        )
        app = create_app()
        app.dependency_overrides[get_playground_service] = lambda: self.service
        self.client = TestClient(app)
        self.addCleanup(self.client.close)
        self.base = f'/api/v1/projects/{self.project}/playground'

    def ask(self, **overrides):
        return self.client.post(
            self.base + '/responses',
            headers=self.actor,
            json=dict(model_id=self.local.id, question='Hello', max_output_tokens=128) | overrides,
        )

    def test_list_filters_embedding_and_has_no_secrets(self):
        with patch.object(self.service, 'installed_models', return_value=[self.local]):
            response = self.client.get(self.base + '/models', headers=self.actor)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.headers['cache-control'], 'no-store')
        self.assertEqual(
            [model['id'] for model in response.json()['models']],
            [self.registered.id, self.local.id],
        )
        self.assertNotIn('api_key', response.text)

    def test_unauthorized_unknown_and_missing_actor(self):
        with patch.object(self.service, 'installed_models') as installed:
            response = self.client.get(
                self.base + '/models', headers={'X-User-Email': 'outsider@example.com'}
            )
            self.assertEqual(response.status_code, 403, response.text)
            self.assertEqual(self.client.get(self.base + '/models').status_code, 422)
            self.assertEqual(
                self.client.get(
                    f'/api/v1/projects/{uuid4()}/playground/models', headers=self.actor
                ).status_code,
                404,
            )
            installed.assert_not_called()

    def test_local_failure_preserves_registered_models(self):
        with patch.object(
            self.service, 'installed_models', side_effect=DocumentError(503, 'Local unavailable')
        ):
            response = self.client.get(self.base + '/models', headers=self.actor)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(len(response.json()['models']), 1)
        self.assertEqual(response.json()['local_error'], 'Local unavailable')

    def test_local_response_and_limits(self):
        with patch.object(
            self.service, 'installed_models', return_value=[self.local]
        ), patch.object(GenerationService, 'generate_local', return_value='안녕하세요') as generate:
            response = self.ask(instructions='Be brief')
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json()['answer'], '안녕하세요')
        self.assertGreaterEqual(response.json()['elapsed_ms'], 0)
        self.assertEqual(response.headers['cache-control'], 'no-store')
        generate.assert_called_once_with('qwen2.5:7b', 'Be brief', 'Hello', 128)

    def test_registered_response(self):
        with patch.object(GenerationService, 'generate', return_value='Answer') as generate:
            response = self.ask(model_id=self.registered.id)
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(generate.call_args.args[-1], 128)

    def test_rejects_uninstalled_embedding_and_foreign_model(self):
        other = ProjectService(self.settings).create_project(ProjectCreate(name='Other')).id
        foreign = self.models.save(
            other, ModelWrite(name='Other', provider='ollama', model='other', purpose='generation')
        )
        with patch.object(
            self.service, 'installed_models', return_value=[self.local]
        ), patch.object(GenerationService, '_generate') as generate:
            for model_id in ['local:missing', self.embed.id, foreign.id]:
                self.assertEqual(self.ask(model_id=model_id).status_code, 422)
            generate.assert_not_called()

    def test_payload_bounds_and_no_echo(self):
        for payload in [
            {'question': ' '},
            {'question': 'x' * 4001},
            {'instructions': 'x' * 2001},
            {'max_output_tokens': 127},
            {'max_output_tokens': 4097},
            {'max_output_tokens': True},
            {'max_output_tokens': '512'},
            {'extra_secret': 'sensitive-sentinel'},
        ]:
            response = self.ask(**payload)
            self.assertEqual(response.status_code, 422)
            self.assertNotIn('sensitive-sentinel', response.text)

    def test_revoked_access_does_not_release_answer(self):
        with patch.object(
            self.service, 'require_project', side_effect=[None, DocumentError(403, 'Revoked')]
        ), patch.object(self.service, 'installed_models', return_value=[self.local]), patch.object(
            GenerationService, 'generate_local', return_value='Secret answer'
        ):
            response = self.ask()
        self.assertEqual(response.status_code, 403)
        self.assertNotIn('Secret answer', response.text)

    def test_installed_models_capabilities(self):
        with patch('app.services.playground.httpx.Client') as provider:
            client = provider.return_value.__enter__.return_value
            client.get.return_value.json.return_value = {
                'models': [{'name': 'embed', 'capabilities': ['embedding']}, {'name': 'chat'}]
            }
            client.post.return_value.json.return_value = {'capabilities': ['completion']}
            models = self.service.installed_models()
        self.assertEqual([item.id for item in models], ['local:chat'])
        self.assertEqual(client.post.call_args.kwargs['json'], {'model': 'chat'})

    def test_provider_error_sanitized(self):
        with patch('app.services.playground.httpx.Client') as provider:
            provider.return_value.__enter__.return_value.get.side_effect = httpx.ConnectError(
                'secret-provider-details'
            )
            with self.assertRaises(DocumentError) as caught:
                self.service.installed_models()
        self.assertNotIn('secret-provider-details', caught.exception.detail)

    def test_service_membership_fallback_only_for_legacy_project(self):
        legacy = ProjectService(self.settings).create_project(ProjectCreate(name='Legacy')).id
        with closing(DocumentService(self.settings).connect()) as connection:
            for project in [self.project, legacy]:
                connection.execute(
                    "INSERT INTO service_settings (project_id, id, members, name, description, created_at, updated_at) VALUES (?, ?, ?, 'Test', '', '2026-12-31', '2026-12-31')",
                    (
                        project,
                        str(uuid4()),
                        json.dumps([{'email': 'legacy@example.com', 'role': 'member'}]),
                    ),
                )
            connection.commit()
        self.service.require_project(legacy, 'legacy@example.com')
        with self.assertRaises(DocumentError) as caught:
            self.service.require_project(self.project, 'legacy@example.com')
        self.assertEqual(caught.exception.status_code, 403)

    def test_output_limit_error_is_actionable(self):
        with patch('app.services.generation.httpx.Client') as provider:
            client = provider.return_value.__enter__.return_value
            client.post.return_value.json.return_value = {
                'done': True,
                'done_reason': 'length',
                'message': {'content': 'Partial'},
            }
            with self.assertRaises(DocumentError) as caught:
                GenerationService(self.settings).generate_local('chat', '', 'Question', 128)
        self.assertIn('출력', caught.exception.detail)
        self.assertNotIn('Partial', caught.exception.detail)

    def test_local_adapter_passes_token_limit_and_prompt(self):
        with patch('app.services.generation.httpx.Client') as provider:
            client = provider.return_value.__enter__.return_value
            client.post.return_value.json.return_value = {
                'done': True,
                'done_reason': 'stop',
                'message': {'content': ' Result '},
            }
            result = GenerationService(self.settings).generate_local(
                'chat', 'Instructions', 'Question', 128
            )
        self.assertEqual(result, 'Result')
        payload = client.post.call_args.kwargs['json']
        self.assertEqual(payload['options']['num_predict'], 128)
        self.assertEqual(payload['messages'][1]['content'], 'Question')


if __name__ == '__main__':
    unittest.main()
