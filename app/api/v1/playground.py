from typing import Annotated
from uuid import UUID
from fastapi import APIRouter, Depends, Header, HTTPException
from fastapi.exceptions import RequestValidationError
from fastapi.routing import APIRoute

from app.services.documents import DocumentError
from app.core.config import get_settings
from app.schemas.playground import PlaygroundRequest, PlaygroundResponse, PlaygroundModels
from app.services.playground import PlaygroundService


class PlaygroundRoute(APIRoute):
    def get_route_handler(self):
        handler = super().get_route_handler()

        async def safe_handler(request):
            try:
                response = await handler(request)
                response.headers['Cache-Control'] = 'no-store'
                return response
            except RequestValidationError as exc:
                raise HTTPException(
                    422,
                    '모델, 서비스·인덱스, 질문(1~4,000자), 답변 지침(최대 2,000자), 출력 길이(128~4,096)와 사용자 정보를 확인하세요.',
                ) from exc
            except DocumentError as exc:
                raise HTTPException(exc.status_code, exc.detail) from exc

        return safe_handler


router = APIRouter(
    prefix='/projects/{project_id}/playground', tags=['playground'], route_class=PlaygroundRoute
)


def get_playground_service():
    return PlaygroundService(get_settings())


Service = Annotated[PlaygroundService, Depends(get_playground_service)]
Actor = Annotated[str, Header(alias='X-User-Email', min_length=3, max_length=254)]


@router.get('/models', response_model=PlaygroundModels)
def models(project_id: UUID, service: Service, actor: Actor):
    return service.models(str(project_id), actor)


@router.post('/responses', response_model=PlaygroundResponse)
def respond(project_id: UUID, payload: PlaygroundRequest, service: Service, actor: Actor):
    return service.respond(str(project_id), actor, payload)


@router.get('/history')
def history(project_id: UUID, service: Service, actor: Actor):
    return service.history(str(project_id), actor)


@router.get('/history/{history_id}', response_model=PlaygroundResponse)
def detail(project_id: UUID, history_id: UUID, service: Service, actor: Actor):
    return service.detail(str(project_id), actor, str(history_id))
