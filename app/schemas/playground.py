from typing import Literal
from uuid import UUID, uuid4
from pydantic import BaseModel, ConfigDict, Field, model_validator
from app.schemas.chat import Citation


class PlaygroundRequest(BaseModel):
    model_config = ConfigDict(str_strip_whitespace=True, extra='forbid')
    model_id: str = Field(min_length=1, max_length=255)
    question: str = Field(min_length=1, max_length=4000)
    instructions: str = Field(default='', max_length=2000)
    max_output_tokens: int = Field(default=512, ge=128, le=4096, strict=True)
    service_id: UUID | None = None
    index_ids: list[UUID] = Field(default_factory=list, max_length=100)
    client_request_id: UUID = Field(default_factory=uuid4)

    @model_validator(mode='after')
    def validate_scope(self):
        if bool(self.service_id) != bool(self.index_ids):
            raise ValueError('서비스와 검색 인덱스를 함께 선택하세요.')
        self.index_ids = list(dict.fromkeys(self.index_ids))
        return self


class PlaygroundModel(BaseModel):
    id: str
    name: str
    model: str
    provider: Literal['ollama', 'openai']
    source: Literal['installed', 'registered']


class PlaygroundModels(BaseModel):
    models: list[PlaygroundModel]
    local_error: str = ''


class PlaygroundResponse(BaseModel):
    id: str
    question: str
    created_at: str
    status: Literal[
        'processing', 'failed', 'completed', 'no_sources', 'insufficient_evidence', 'unavailable'
    ]
    model_id: str
    instructions: str
    max_output_tokens: int
    service_id: str | None
    index_ids: list[str]
    citations: list[Citation]
    answer: str
    model: str
    provider: Literal['ollama', 'openai']
    elapsed_ms: int
