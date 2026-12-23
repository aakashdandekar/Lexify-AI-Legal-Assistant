from fastapi import APIRouter, Depends, File, Form, Query, Request, UploadFile, status
from fastapi.responses import StreamingResponse
from redis.asyncio import Redis
from sqlalchemy.ext.asyncio import AsyncSession

from src.chatmodule.schema import ChatMessageRequest, SessionDetailResponse, SessionResponse
from src.chatmodule.service import ChatService
from src.utils.database import get_db
from src.utils.parser import parse_upload
from src.utils.rate_limit import rate_limit
from src.utils.redis import get_redis
from src.utils.security import AuthenticatedUser, get_current_user

router = APIRouter(tags=["Chat Module"])


@router.post("/sessions", response_model=SessionResponse, status_code=status.HTTP_201_CREATED)
@rate_limit(max_requests=20, window_seconds=60, scope="chat_new_session")
async def create_session(
    request: Request,
    file: UploadFile = File(...),
    client_id: str | None = Form(default=None),
    current_user: AuthenticatedUser = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
    redis_client: Redis = Depends(get_redis),
) -> SessionResponse:
    parsed = await parse_upload(file)
    return await ChatService(db, redis_client).create_session(
        current_user.user_id,
        parsed,
        client_id=client_id,
    )


@router.post("/sessions/{session_id}/message")
@rate_limit(max_requests=20, window_seconds=60, scope="chat_message")
async def send_message(
    request: Request,
    session_id: str,
    payload: ChatMessageRequest,
    current_user: AuthenticatedUser = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
    redis_client: Redis = Depends(get_redis),
) -> StreamingResponse:
    service = ChatService(db, redis_client)
    return StreamingResponse(
        service.stream_message(current_user.user_id, session_id, payload.query),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )


@router.post("/sessions/{session_id}/save", response_model=SessionResponse)
async def save_session(
    session_id: str,
    current_user: AuthenticatedUser = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
    redis_client: Redis = Depends(get_redis),
) -> SessionResponse:
    return await ChatService(db, redis_client).save_session(current_user.user_id, session_id)


@router.get("/sessions", response_model=list[SessionResponse])
async def list_sessions(
    saved_only: bool = Query(default=False),
    current_user: AuthenticatedUser = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
    redis_client: Redis = Depends(get_redis),
) -> list[SessionResponse]:
    return await ChatService(db, redis_client).list_sessions(
        current_user.user_id, saved_only=saved_only
    )


@router.get("/sessions/{session_id}", response_model=SessionDetailResponse)
async def get_session(
    session_id: str,
    current_user: AuthenticatedUser = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
    redis_client: Redis = Depends(get_redis),
) -> SessionDetailResponse:
    return await ChatService(db, redis_client).get_session(current_user.user_id, session_id)


@router.delete("/sessions/{session_id}")
async def delete_session(
    session_id: str,
    current_user: AuthenticatedUser = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
    redis_client: Redis = Depends(get_redis),
) -> dict[str, str]:
    return await ChatService(db, redis_client).delete_session(current_user.user_id, session_id)
