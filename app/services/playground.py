from contextlib import closing
from time import perf_counter
from datetime import datetime, timezone
from uuid import uuid4
import json

import httpx

from app.schemas.playground import PlaygroundModel, PlaygroundModels, PlaygroundResponse
from app.services.documents import DocumentError, DocumentService
from app.services.generation import GenerationService
from app.services.chat import ChatService
from app.schemas.chat import SearchRequest
from app.services.models import ModelService
from app.services.projects import ProjectService, ProjectError


class PlaygroundService:
    def __init__(self, settings):
        self.settings = settings

    def require_project(self, project_id, actor):
        email = actor.strip().lower()
        if not email:
            raise DocumentError(401, '로그인이 필요합니다.')
        try:
            with closing(ProjectService(self.settings).connect()) as connection:
                project = ProjectService.read_project(connection, project_id)
        except ProjectError as exc:
            raise DocumentError(exc.status_code, exc.detail) from exc
        if project.creator_email == email or any(
            member.email == email for member in project.members
        ):
            return
        # Older projects can identify users through their existing service memberships.
        if project.creator_email is not None:
            raise DocumentError(403, '이 프로젝트의 Playground에 접근할 권한이 없습니다.')
        with closing(DocumentService(self.settings).connect()) as connection:
            columns = {
                row['name'] for row in connection.execute('PRAGMA table_info(service_settings)')
            }
            if 'members' not in columns:
                raise DocumentError(403, '이 프로젝트의 Playground에 접근할 권한이 없습니다.')
            rows = connection.execute(
                'SELECT members FROM service_settings WHERE project_id = ?', (project_id,)
            )
            if any(
                any(
                    member['email'].strip().lower() == email
                    for member in json.loads(row['members'])
                )
                for row in rows
            ):
                return
        raise DocumentError(403, '이 프로젝트의 Playground에 접근할 권한이 없습니다.')

    def installed_models(self):
        base = self.settings.embedding_base_url.rstrip('/')
        try:
            with httpx.Client(timeout=5) as client:
                response = client.get(base + '/api/tags')
                response.raise_for_status()
                items = response.json()['models']
                if not isinstance(items, list):
                    raise ValueError('Invalid model list')
                result = []
                for item in items[:50]:
                    name = item.get('name')
                    if not isinstance(name, str) or not name or len(name) > 249:
                        continue
                    capabilities = item.get('capabilities')
                    if not isinstance(capabilities, list):
                        info = client.post(base + '/api/show', json={'model': name})
                        info.raise_for_status()
                        capabilities = info.json().get('capabilities', [])
                    if 'completion' in capabilities:
                        result.append(
                            PlaygroundModel(
                                id='local:' + name,
                                name=name,
                                model=name,
                                provider='ollama',
                                source='installed',
                            )
                        )
                return result
        except (httpx.HTTPError, ValueError, KeyError, TypeError, AttributeError) as exc:
            raise DocumentError(
                503, '로컬 모델 목록을 불러오지 못했습니다. Ollama 실행 상태를 확인하세요.'
            ) from exc

    def models(self, project_id, actor):
        self.require_project(project_id, actor)
        models = [
            PlaygroundModel(
                id=item.id,
                name=item.name,
                model=item.model,
                provider=item.provider,
                source='registered',
            )
            for item in ModelService(self.settings).list_models(project_id)
            if item.purpose == 'generation'
        ]
        local_error = ''
        try:
            registered = {(item.provider, item.model) for item in models}
            models.extend(
                item
                for item in self.installed_models()
                if (item.provider, item.model) not in registered
            )
        except DocumentError as exc:
            local_error = exc.detail
        return PlaygroundModels(models=models, local_error=local_error)

    def connect(self):
        connection = ChatService(self.settings).connect()
        connection.executescript("""
            CREATE TABLE IF NOT EXISTS playground_history (
                id TEXT PRIMARY KEY, project_id TEXT NOT NULL, owner TEXT NOT NULL,
                request_id TEXT NOT NULL, service_id TEXT, payload TEXT NOT NULL,
                model TEXT NOT NULL DEFAULT '', provider TEXT NOT NULL DEFAULT 'ollama',
                question TEXT NOT NULL, answer TEXT NOT NULL DEFAULT '',
                status TEXT NOT NULL, citations TEXT NOT NULL DEFAULT '[]',
                elapsed_ms INTEGER NOT NULL DEFAULT 0, created_at TEXT NOT NULL,
                attempt_id TEXT NOT NULL,
                UNIQUE(project_id, owner, request_id)
            );
            CREATE INDEX IF NOT EXISTS playground_history_owner
                ON playground_history(project_id, owner, created_at DESC);
        """)
        return connection

    def check_scope(self, connection, project_id, actor, service_id, index_ids=None):
        if service_id:
            ChatService.require_service(connection, project_id, service_id, actor)
            if index_ids is not None:
                ChatService.require_indices(connection, project_id, service_id, index_ids)

    def public_history(self, connection, row):
        payload = json.loads(row['payload'])
        message = ChatService(self.settings).public_message(connection, row, row)
        return PlaygroundResponse(
            **message,
            model=row['model'],
            provider=row['provider'],
            elapsed_ms=row['elapsed_ms'],
            model_id=payload['model_id'],
            instructions=payload['instructions'],
            max_output_tokens=payload['max_output_tokens'],
            service_id=row['service_id'],
            index_ids=payload['index_ids'],
        )

    def history(self, project_id, actor):
        self.require_project(project_id, actor)
        with closing(self.connect()) as connection:
            # Apply service access before LIMIT so revoked histories do not hide accessible rows.
            allowed = {
                row['id']
                for row in connection.execute(
                    'SELECT id, members FROM service_settings WHERE project_id = ?', (project_id,)
                )
                if any(m['email'] == actor.strip().lower() for m in json.loads(row['members']))
            }
            placeholders = ','.join('?' for _ in allowed) or 'NULL'
            rows = connection.execute(
                f"SELECT * FROM playground_history WHERE project_id = ? AND owner = ? AND (service_id IS NULL OR service_id IN ({placeholders})) ORDER BY created_at DESC, id DESC LIMIT 100",
                (project_id, actor.strip().lower(), *allowed),
            )
            return [
                dict(
                    id=row['id'],
                    question=row['question'],
                    created_at=row['created_at'],
                    model=row['model'],
                    service_id=row['service_id'],
                    status=row['status'],
                )
                for row in rows
            ]

    def detail(self, project_id, actor, history_id):
        self.require_project(project_id, actor)
        with closing(self.connect()) as connection:
            row = connection.execute(
                'SELECT * FROM playground_history WHERE project_id = ? AND owner = ? AND id = ?',
                (project_id, actor.strip().lower(), history_id),
            ).fetchone()
            if row is None:
                raise DocumentError(404, '질문 기록을 찾을 수 없습니다.')
            self.check_scope(connection, project_id, actor, row['service_id'])
            return self.public_history(connection, row)

    def respond(self, project_id, actor, payload):
        self.require_project(project_id, actor)
        started = perf_counter()
        service_id = str(payload.service_id) if payload.service_id else None
        ids = [str(value) for value in payload.index_ids]
        serialized = payload.model_dump_json(exclude={'client_request_id'})
        history_id, attempt_id = str(uuid4()), str(uuid4())
        now = datetime.now(timezone.utc).isoformat()
        with closing(self.connect()) as connection, connection:
            connection.execute('BEGIN IMMEDIATE')
            self.check_scope(connection, project_id, actor, service_id, ids)
            previous = connection.execute(
                'SELECT * FROM playground_history WHERE project_id = ? AND owner = ? AND request_id = ?',
                (project_id, actor.strip().lower(), str(payload.client_request_id)),
            ).fetchone()
            if previous:
                if previous['payload'] != serialized:
                    raise DocumentError(
                        409, '같은 요청 ID로 다른 질문이나 설정을 보낼 수 없습니다.'
                    )
                if previous['status'] not in ('processing', 'failed'):
                    return self.public_history(connection, previous)
                age = (
                    datetime.now(timezone.utc) - datetime.fromisoformat(previous['created_at'])
                ).total_seconds()
                if (
                    previous['status'] == 'processing'
                    and age < self.settings.embedding_timeout_seconds * 3 + 360
                ):
                    raise DocumentError(
                        409, '답변을 생성 중입니다. 잠시 후 히스토리를 새로고침하세요.'
                    )
                history_id = previous['id']
                connection.execute(
                    "UPDATE playground_history SET status = 'processing', answer = '', created_at = ?, attempt_id = ? WHERE id = ?",
                    (now, attempt_id, history_id),
                )
            else:
                connection.execute(
                    "INSERT INTO playground_history (id, project_id, owner, request_id, service_id, payload, question, status, created_at, attempt_id) VALUES (?, ?, ?, ?, ?, ?, ?, 'processing', ?, ?)",
                    (
                        history_id,
                        project_id,
                        actor.strip().lower(),
                        str(payload.client_request_id),
                        service_id,
                        serialized,
                        payload.question,
                        now,
                        attempt_id,
                    ),
                )
        try:
            generator = GenerationService(self.settings)
            if payload.model_id.startswith('local:'):
                selected = next(
                    (item for item in self.installed_models() if item.id == payload.model_id), None
                )
                if selected is None:
                    raise DocumentError(
                        422, '설치된 답변 생성 모델을 선택하세요. 모델 목록을 새로고침하세요.'
                    )

                def generate(instructions, prompt):
                    return generator.generate_local(
                        selected.model, instructions, prompt, payload.max_output_tokens
                    )

            else:
                selected = next(
                    (
                        item
                        for item in ModelService(self.settings).list_models(project_id)
                        if item.id == payload.model_id and item.purpose == 'generation'
                    ),
                    None,
                )
                if selected is None:
                    raise DocumentError(422, '현재 프로젝트의 답변 생성 모델을 선택하세요.')

                def generate(instructions, prompt):
                    return generator.generate(
                        project_id, selected.id, instructions, prompt, payload.max_output_tokens
                    )

            with closing(self.connect()) as connection, connection:
                connection.execute(
                    'UPDATE playground_history SET model = ?, provider = ? WHERE id = ? AND attempt_id = ?',
                    (selected.model, selected.provider, history_id, attempt_id),
                )
            if service_id:
                chat = ChatService(self.settings)
                sources = chat.search(
                    project_id,
                    service_id,
                    actor,
                    SearchRequest(question=payload.question, index_ids=payload.index_ids),
                )
                with closing(self.connect()) as connection:
                    service = chat.require_service(connection, project_id, service_id, actor)
                status, answer, sources = chat.grounded_answer(
                    sources,
                    payload.question,
                    payload.instructions or service['system_prompt'],
                    generate,
                )
            else:
                answer = generate(
                    payload.instructions or '질문에 한국어로 명확하고 간결하게 답변하세요.',
                    payload.question,
                )
                status, sources = 'completed', []
            self.require_project(project_id, actor)
            with closing(self.connect()) as connection, connection:
                connection.execute('BEGIN IMMEDIATE')
                self.check_scope(connection, project_id, actor, service_id, ids)
                refs = [
                    {
                        k: v
                        for k, v in source.items()
                        if k not in ('content', 'filename', 'available')
                    }
                    for source in sources
                ]
                updated = connection.execute(
                    'UPDATE playground_history SET answer = ?, status = ?, citations = ?, model = ?, provider = ?, elapsed_ms = ? WHERE id = ? AND attempt_id = ?',
                    (
                        answer,
                        status,
                        json.dumps(refs),
                        selected.model,
                        selected.provider,
                        round((perf_counter() - started) * 1000),
                        history_id,
                        attempt_id,
                    ),
                )
                if not updated.rowcount:
                    raise DocumentError(409, '요청이 만료되었습니다. 질문 기록을 확인하세요.')
                row = connection.execute(
                    'SELECT * FROM playground_history WHERE id = ?', (history_id,)
                ).fetchone()
                return self.public_history(connection, row)
        except Exception as exc:
            detail = (
                exc.detail
                if isinstance(exc, DocumentError)
                else '답변 생성에 실패했습니다. 다시 시도하세요.'
            )
            with closing(self.connect()) as connection, connection:
                connection.execute(
                    "UPDATE playground_history SET status = 'failed', answer = ?, elapsed_ms = ? WHERE id = ? AND attempt_id = ?",
                    (detail, round((perf_counter() - started) * 1000), history_id, attempt_id),
                )
            raise
