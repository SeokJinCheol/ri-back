import json
import sqlite3
import tempfile
import unittest
from contextlib import closing
from pathlib import Path
from unittest.mock import patch

from pydantic import ValidationError
from app.core.config import Settings
from app.schemas.indices import IndexCreate, IndexPolicy
from app.schemas.documents import DocumentUpdate
from app.services.documents import DocumentError, DocumentService, policy_chunks, chunk_text
from app.services.indices import IndexService
import test_chat


class PolicyTests(unittest.TestCase):
    setUp = test_chat.ChatTests.setUp
    search = test_chat.ChatTests.search
    conversation = test_chat.ChatTests.conversation
    ask = test_chat.ChatTests.ask

    def change(self, policy, index=None):
        index = index or self.index
        return IndexService(self.settings).update(
            self.project,
            index.id,
            IndexCreate(
                name=index.name,
                service_id=index.service_id,
                service_name=index.service_name,
                policy=policy,
            ),
        )

    def test_validation_and_legacy_defaults(self):
        self.assertEqual(self.index.policy, IndexPolicy())
        self.assertEqual(self.docs.list_documents(self.project)[0].needs_reprocessing, False)
        for value in [
            {'chunk_overlap': 800},
            {'chunk_size': 99},
            {'chunk_size': True},
            {'search_mode': 'unknown'},
            {'chunk_strategy': 'unknown'},
            {'unexpected': 1},
        ]:
            with self.assertRaises(ValidationError):
                IndexPolicy(**value)
        self.assertEqual(self.change(None).policy_version, 1)

    def test_policy_versions_processing_status_and_revert(self):
        hybrid = self.change(IndexPolicy(search_mode='hybrid'))
        self.assertEqual(hybrid.policy_version, 2)
        self.assertFalse(self.docs.list_documents(self.project)[0].needs_reprocessing)
        changed = self.change(IndexPolicy(search_mode='hybrid', chunk_strategy='section'))
        self.assertEqual(changed.policy_version, 3)
        self.assertTrue(self.docs.list_documents(self.project)[0].needs_reprocessing)
        self.assertTrue(
            self.docs.list_chunks(self.project, self.doc.id, 0, 50).document.needs_reprocessing
        )
        self.assertEqual(self.change(changed.policy).policy_version, 3)
        self.assertEqual(self.change(None).policy, changed.policy)
        self.change(IndexPolicy())
        self.assertFalse(self.docs.list_documents(self.project)[0].needs_reprocessing)

    def test_upload_uses_saved_policy_and_records_version(self):
        policy = IndexPolicy(chunk_strategy='section', chunk_size=100, chunk_overlap=0)
        index = self.change(policy)
        text = '# A\n' + 'a' * 90 + '\n# B\n' + 'b' * 90
        self.embed_mock.side_effect = lambda chunks: [[1.0, 0.0] for _ in chunks]
        doc = self.docs.ingest(self.project, 'new.md', text.encode(), self.index.id)
        self.assertEqual(doc.policy_version, index.policy_version)
        self.assertEqual(doc.chunk_count, 2)
        self.assertFalse(doc.needs_reprocessing)
        chunks = self.docs.list_chunks(self.project, doc.id, 0, 50).items
        self.assertTrue(chunks[0].content.startswith('# A'))
        self.assertTrue(chunks[1].content.startswith('# B'))
        self.assertTrue(
            self.docs.list_chunks(self.project, self.doc.id, 0, 50).document.needs_reprocessing
        )

    def test_policy_change_during_embedding_rolls_back_upload(self):
        def embedding(chunks):
            self.change(IndexPolicy(chunk_size=400))
            return [[1.0, 0.0] for _ in chunks]

        self.embed_mock.side_effect = embedding
        with self.assertRaises(DocumentError) as error:
            self.docs.ingest(self.project, 'race.txt', b'New document', self.index.id)
        self.assertEqual(error.exception.status_code, 409)
        self.assertEqual(len(self.docs.list_documents(self.project)), 1)

    def test_document_move_compares_actual_policy_not_version_number(self):
        other = IndexService(self.settings).create(
            self.project,
            IndexCreate(
                name='Manuals',
                service_id=self.index.service_id,
                service_name='Service',
                policy=IndexPolicy(chunk_strategy='section'),
            ),
        )
        moved = self.docs.update_document(
            self.project, self.doc.id, DocumentUpdate(filename='renamed.txt', index_id=other.id)
        )
        self.assertTrue(moved.needs_reprocessing)
        self.assertEqual(moved.policy_version, 1)
        returned = self.docs.update_document(
            self.project,
            self.doc.id,
            DocumentUpdate(filename='renamed.txt', index_id=self.index.id),
        )
        self.assertFalse(returned.needs_reprocessing)

    def test_hybrid_finds_product_code_despite_lower_vector_similarity(self):
        with patch.object(DocumentService, 'embed', return_value=[[0.8, 0.6]]):
            match = self.docs.ingest(
                self.project, 'spec.txt', b'ZX-42 torque: 18 Nm', self.index.id
            )
        self.assertEqual(
            self.search(question='ZX-42', top_k=1).json()['sources'][0]['document_id'], self.doc.id
        )
        self.change(IndexPolicy(document_type='specification', search_mode='hybrid'))
        result = self.search(question='ZX-42', top_k=1)
        self.assertEqual(result.status_code, 200, result.text)
        self.assertEqual(result.json()['sources'][0]['document_id'], match.id)
        self.assertAlmostEqual(result.json()['sources'][0]['score'], 0.8)

    def test_mixed_search_policies_do_not_penalize_hybrid_without_keyword_match(self):
        self.change(IndexPolicy(search_mode='hybrid'))
        other = IndexService(self.settings).create(
            self.project,
            IndexCreate(name='Vector', service_id=self.index.service_id, service_name='Service'),
        )
        with patch.object(DocumentService, 'embed', return_value=[[0.8, 0.6]]):
            self.docs.ingest(self.project, 'other.txt', b'Another subject.', other.id)
        result = self.search(
            question='unmatched-query', index_ids=[self.index.id, other.id], top_k=1
        )
        self.assertEqual(result.json()['sources'][0]['document_id'], self.doc.id)

    def test_search_and_saved_citations_refresh_reprocessing_status(self):
        conversation = self.conversation()
        with patch(
            'app.services.generation.GenerationService.generate', return_value='20 days [1]'
        ):
            answer = self.ask(conversation)
        self.assertEqual(answer.status_code, 200, answer.text)
        self.change(IndexPolicy(chunk_strategy='paragraph'))
        self.assertTrue(self.search().json()['sources'][0]['needs_reprocessing'])
        saved = self.client.get(
            f'/api/v1/conversations/{conversation}/messages', headers=self.actor
        )
        self.assertTrue(saved.json()[0]['citations'][0]['needs_reprocessing'])

    def test_multiple_indices_keep_service_scope_and_deduplicate(self):
        self.change(IndexPolicy(search_mode='hybrid'))
        other = IndexService(self.settings).create(
            self.project,
            IndexCreate(name='Other', service_id=self.index.service_id, service_name='Service'),
        )
        self.docs.ingest(self.project, 'copy.txt', b'Vacation is 20 days.', other.id)
        result = self.search(index_ids=[self.index.id, other.id]).json()['sources']
        self.assertEqual(len(result), 1)
        self.assertIn(result[0]['index_id'], [self.index.id, other.id])


class ChunkPolicyTests(unittest.TestCase):
    def test_fixed_policy_preserves_existing_chunks(self):
        text = '0123456789' * 300
        self.assertEqual(policy_chunks(text, IndexPolicy()), chunk_text(text, 800, 100))

    def test_paragraph_boundary_and_large_table_fallback(self):
        text = '가' * 70 + '\n\n' + '나' * 70
        chunks = policy_chunks(
            text, IndexPolicy(chunk_strategy='paragraph', chunk_size=100, chunk_overlap=0)
        )
        self.assertEqual(chunks, ['가' * 70, '나' * 70])
        long_line = '|code|value|' * 60
        chunks = policy_chunks(
            long_line, IndexPolicy(chunk_strategy='paragraph', chunk_size=100, chunk_overlap=0)
        )
        self.assertEqual(''.join(chunks), long_line)
        self.assertTrue(all(len(chunk) <= 100 for chunk in chunks))

    def test_korean_clause_boundaries(self):
        text = '제1조 (목적)\n첫 번째 조항\n제2조 (범위)\n두 번째 조항'
        chunks = policy_chunks(text, IndexPolicy(chunk_strategy='section'))
        self.assertEqual(len(chunks), 2)
        self.assertTrue(chunks[1].startswith('제2조'))

    def test_migration_preserves_custom_legacy_chunk_limits(self):
        with tempfile.TemporaryDirectory() as folder:
            settings = Settings(
                _env_file=None,
                document_db_path=Path(folder) / 'custom.db',
                chunk_size=8000,
                chunk_overlap=3000,
            )
            with closing(DocumentService(settings).connect()) as connection:
                policy, _ = DocumentService(settings).index_policy(connection, 'project', None)
                self.assertEqual(policy.chunk_overlap, 3000)

    def test_migration_is_additive_idempotent_and_preserves_data(self):
        with tempfile.TemporaryDirectory() as folder:
            settings = Settings(_env_file=None, document_db_path=Path(folder) / 'legacy.db')
            with closing(sqlite3.connect(settings.document_db_path)) as connection, connection:
                connection.executescript('''
                    CREATE TABLE indices (id TEXT PRIMARY KEY, project_id TEXT NOT NULL, name TEXT NOT NULL,
                    description TEXT NOT NULL, service_id TEXT NOT NULL, service_name TEXT NOT NULL, created_at TEXT NOT NULL);
                    INSERT INTO indices VALUES ('idx', 'project', 'Legacy', '', 'service', 'Service', '2026-01-01');
                    CREATE TABLE documents (id TEXT PRIMARY KEY, project_id TEXT NOT NULL, filename TEXT NOT NULL,
                    size_bytes INTEGER NOT NULL, chunk_count INTEGER NOT NULL, embedding_model TEXT NOT NULL,
                    embedding_dimensions INTEGER NOT NULL, created_at TEXT NOT NULL);
                    INSERT INTO documents VALUES ('doc', 'project', 'original.txt', 5, 1, 'embeddinggemma', 2, '2026-01-01');
                    CREATE TABLE chunks (document_id TEXT NOT NULL REFERENCES documents(id) ON DELETE CASCADE,
                    chunk_index INTEGER NOT NULL, content TEXT NOT NULL, embedding TEXT NOT NULL, PRIMARY KEY(document_id, chunk_index));
                    INSERT INTO chunks VALUES ('doc', 0, 'hello', '[1,0]');
                ''')
            service = DocumentService(settings)
            for _ in range(2):
                with closing(service.connect()) as connection:
                    index = connection.execute('SELECT * FROM indices').fetchone()
                    self.assertEqual(json.loads(index['policy'])['search_mode'], 'vector')
                    self.assertEqual(index['policy_version'], 1)
                    self.assertEqual(
                        connection.execute('SELECT content FROM chunks').fetchone()[0], 'hello'
                    )
                self.assertFalse(service.list_documents('project')[0].needs_reprocessing)


class PolicyApiTests(unittest.TestCase):
    def setUp(self):
        import test_indices

        test_indices.IndexTests.setUp(self)

    def tearDown(self):
        self.client.close()
        self.temp.cleanup()

    def test_create_edit_and_older_client_preserve_policy(self):
        policy = IndexPolicy(
            document_type='manual', chunk_strategy='section', search_mode='hybrid'
        ).model_dump()
        response = self.client.post(self.url, json=self.payload | {'policy': policy})
        self.assertEqual(response.status_code, 201, response.text)
        index = response.json()
        self.assertEqual(index['policy'], policy)
        url = f"{self.url}/{index['id']}"
        old_client = self.client.put(url, json=self.payload | {'name': 'Renamed'})
        self.assertEqual(old_client.status_code, 200, old_client.text)
        self.assertEqual(old_client.json()['policy'], policy)
        self.assertEqual(old_client.json()['policy_version'], 1)
        changed = self.client.put(
            url, json=self.payload | {'policy': policy | {'chunk_size': 1200}}
        )
        self.assertEqual(changed.status_code, 200, changed.text)
        self.assertEqual(changed.json()['policy_version'], 2)
        self.assertEqual(self.client.get(url).json()['policy']['chunk_size'], 1200)
        invalid = self.client.put(
            url, json=self.payload | {'policy': policy | {'chunk_overlap': 800}}
        )
        self.assertEqual(invalid.status_code, 422)
        self.assertEqual(self.client.get(url).json()['policy_version'], 2)
