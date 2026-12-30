from uuid import UUID
from typing import Literal
from pydantic import BaseModel, ConfigDict, Field, model_validator


class IndexPolicy(BaseModel):
    model_config = ConfigDict(extra='forbid')
    document_type: Literal['general', 'regulation', 'specification', 'manual'] = 'general'
    chunk_strategy: Literal['fixed', 'paragraph', 'section'] = 'fixed'
    chunk_size: int = Field(default=800, ge=100, le=8000, strict=True)
    chunk_overlap: int = Field(default=100, ge=0, le=7999, strict=True)
    search_mode: Literal['vector', 'hybrid'] = 'vector'

    @model_validator(mode='after')
    def validate_overlap(self):
        if self.chunk_overlap >= self.chunk_size:
            raise ValueError('chunk_overlap must be smaller than chunk_size')
        return self

    def processing(self):
        # Type labels and search settings do not change stored chunks.
        return self.model_dump(include={'chunk_strategy', 'chunk_size', 'chunk_overlap'})


class IndexCreate(BaseModel):
    model_config = ConfigDict(str_strip_whitespace=True)
    name: str = Field(min_length=1, max_length=80)
    description: str = Field(default='', max_length=500)
    service_id: UUID
    service_name: str = Field(min_length=1, max_length=80)
    policy: IndexPolicy | None = None


class IndexResponse(IndexCreate):
    id: str
    project_id: str
    created_at: str
    updated_at: str
    document_count: int = 0
    policy: IndexPolicy = Field(default_factory=IndexPolicy)
    policy_version: int = 1
