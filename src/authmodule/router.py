from fastapi import APIRouter, Body, Depends, Request, status
from redis.asyncio import Redis
from sqlalchemy.ext.asyncio import AsyncSession

from src.authmodule.schema import (
    LoginRequest,
    LogoutRequest,
    RefreshRequest,
    RegisterRequest,
    TokenResponse,
)
from src.authmodule.service import AuthService
from src.utils.database import get_db
from src.utils.redis import get_redis, rate_limit
from src.utils.security import AuthenticatedUser, get_current_user

router = APIRouter(prefix="/auth", tags=["Auth"])


@router.post("/register", response_model=TokenResponse, status_code=status.HTTP_201_CREATED)
@rate_limit(max_requests=5, window_seconds=900, scope="register")
async def register(
    request: Request,
    payload: RegisterRequest,
    db: AsyncSession = Depends(get_db),
    redis_client: Redis = Depends(get_redis),
) -> TokenResponse:
    return await AuthService(db, redis_client).register(payload)


@router.post("/login", response_model=TokenResponse)
@rate_limit(
    max_requests=3,
    window_seconds=900,
    scope="login",
    on_failure_only=True,
    key_builder=lambda kw: (
        f"{kw['request'].client.host if kw.get('request') and kw['request'].client else 'unknown'}:"
        f"{kw['payload'].email.strip().lower() if kw.get('payload') else 'unknown'}"
    ),
)
async def login(
    request: Request,
    payload: LoginRequest,
    db: AsyncSession = Depends(get_db),
    redis_client: Redis = Depends(get_redis),
) -> TokenResponse:
    return await AuthService(db, redis_client).login(payload)


@router.post("/refresh", response_model=TokenResponse)
@rate_limit(max_requests=10, window_seconds=60, scope="refresh")
async def refresh(
    request: Request,
    payload: RefreshRequest,
    db: AsyncSession = Depends(get_db),
    redis_client: Redis = Depends(get_redis),
) -> TokenResponse:
    return await AuthService(db, redis_client).refresh(payload.refresh_token)


@router.post("/logout")
async def logout(
    payload: LogoutRequest | None = Body(default=None),
    current_user: AuthenticatedUser = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
    redis_client: Redis = Depends(get_redis),
) -> dict[str, str]:
    return await AuthService(db, redis_client).logout(
        current_user,
        refresh_token=payload.refresh_token if payload else None,
    )
