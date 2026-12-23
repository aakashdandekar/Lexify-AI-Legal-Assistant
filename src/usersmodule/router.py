from fastapi import APIRouter, Depends, Query, Request, status
from redis.asyncio import Redis
from sqlalchemy.ext.asyncio import AsyncSession

from src.usersmodule.schema import (
    AuditLogResponse,
    ClientCreate,
    ClientResponse,
    ProfileResponse,
    UpdateProfileRequest,
)
from src.usersmodule.service import UserService
from src.utils.database import get_db
from src.utils.rate_limit import rate_limit
from src.utils.redis import get_redis
from src.utils.security import AuthenticatedUser, get_current_user

router = APIRouter(tags=["User Modules"])


@router.get("/profile", response_model=ProfileResponse)
async def get_profile(
    current_user: AuthenticatedUser = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
    redis_client: Redis = Depends(get_redis),
) -> ProfileResponse:
    return await UserService(db, redis_client).get_profile(current_user.user_id)


@router.patch("/profile", response_model=ProfileResponse)
async def update_profile(
    payload: UpdateProfileRequest,
    current_user: AuthenticatedUser = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
    redis_client: Redis = Depends(get_redis),
) -> ProfileResponse:
    return await UserService(db, redis_client).update_profile(current_user.user_id, payload)


@router.post("/clients", response_model=ClientResponse, status_code=status.HTTP_201_CREATED)
async def create_client(
    payload: ClientCreate,
    current_user: AuthenticatedUser = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> ClientResponse:
    return await UserService(db).create_client(current_user.user_id, payload)


@router.get("/clients", response_model=list[ClientResponse])
async def list_clients(
    current_user: AuthenticatedUser = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> list[ClientResponse]:
    return await UserService(db).list_clients(current_user.user_id)


@router.delete("/clients/{client_id}")
async def delete_client(
    client_id: str,
    current_user: AuthenticatedUser = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> dict[str, str]:
    return await UserService(db).delete_client(current_user.user_id, client_id)


@router.get("/audit-logs", response_model=list[AuditLogResponse])
async def list_audit_logs(
    limit: int = Query(default=50, ge=1, le=200),
    current_user: AuthenticatedUser = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> list[AuditLogResponse]:
    return await UserService(db).list_audit_logs(current_user.user_id, limit=limit)


@router.delete("/account")
@rate_limit(max_requests=3, window_seconds=3600, scope="delete_account")
async def delete_account(
    request: Request,
    current_user: AuthenticatedUser = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
    redis_client: Redis = Depends(get_redis),
) -> dict[str, str]:
    return await UserService(db, redis_client).delete_account(current_user)
