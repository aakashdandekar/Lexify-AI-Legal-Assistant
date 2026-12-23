from fastapi import HTTPException, status
from redis.asyncio import Redis
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from src.authmodule.model import User
from src.authmodule.schema import LoginRequest, RegisterRequest, TokenResponse
from src.usersmodule.model import AuditLog
from src.utils.security import (
    REFRESH_PREFIX,
    AuthenticatedUser,
    create_access_token,
    create_refresh_token,
    decode_access_token,
    hash_password,
    revoke_token,
    verify_password,
)

PROFILE_CACHE_PREFIX = "users:profile:"


class AuthService:
    def __init__(self, db: AsyncSession, redis_client: Redis | None = None) -> None:
        self.db = db
        self.redis = redis_client

    async def register(self, payload: RegisterRequest) -> TokenResponse:
        email = payload.email.strip().lower()
        existing = await self.db.execute(select(User).where(User.email == email))
        if existing.scalar_one_or_none():
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="User already exists",
            )

        user = User(
            name=payload.name.strip(),
            email=email,
            password_hash=hash_password(payload.password),
            access_tier="B2C",
        )
        self.db.add(user)
        await self.db.flush()
        self.db.add(AuditLog(user_id=user.id, module="auth", action="register", resource_id=user.id))
        await self.db.commit()

        refresh_token, refresh_jti, refresh_ttl = create_refresh_token(user.id)
        if self.redis is not None:
            await self.redis.set(f"{REFRESH_PREFIX}{refresh_jti}", user.id, ex=refresh_ttl)
        return TokenResponse(
            access_token=create_access_token(user.id),
            refresh_token=refresh_token,
        )

    async def login(self, payload: LoginRequest) -> TokenResponse:
        email = payload.email.strip().lower()
        result = await self.db.execute(select(User).where(User.email == email))
        user = result.scalar_one_or_none()
        if not user or not verify_password(payload.password, user.password_hash):
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="Invalid credentials",
            )

        self.db.add(AuditLog(user_id=user.id, module="auth", action="login", resource_id=user.id))
        await self.db.commit()

        refresh_token, refresh_jti, refresh_ttl = create_refresh_token(user.id)
        if self.redis is not None:
            await self.redis.set(f"{REFRESH_PREFIX}{refresh_jti}", user.id, ex=refresh_ttl)
        return TokenResponse(
            access_token=create_access_token(user.id),
            refresh_token=refresh_token,
        )

    async def refresh(self, refresh_token: str) -> TokenResponse:
        if self.redis is None:
            raise RuntimeError("Redis client is required for token refresh")
        token_data = decode_access_token(refresh_token, expected_type="refresh")
        stored_user_id = await self.redis.get(f"{REFRESH_PREFIX}{token_data.jti}")
        if not stored_user_id or stored_user_id != token_data.user_id:
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="Refresh token is invalid or revoked",
            )

        await self.redis.delete(f"{REFRESH_PREFIX}{token_data.jti}")
        new_refresh, new_jti, refresh_ttl = create_refresh_token(token_data.user_id)
        await self.redis.set(f"{REFRESH_PREFIX}{new_jti}", token_data.user_id, ex=refresh_ttl)
        self.db.add(
            AuditLog(
                user_id=token_data.user_id,
                module="auth",
                action="refresh_token",
                resource_id=token_data.user_id,
            )
        )
        await self.db.commit()
        return TokenResponse(
            access_token=create_access_token(token_data.user_id),
            refresh_token=new_refresh,
        )

    async def logout(self, current_user: AuthenticatedUser, refresh_token: str | None = None) -> dict[str, str]:
        if self.redis is None:
            raise RuntimeError("Redis client is required for logout")
        await revoke_token(self.redis, current_user.jti, current_user.exp)
        if refresh_token:
            refresh_data = decode_access_token(refresh_token, expected_type="refresh")
            if refresh_data.user_id == current_user.user_id:
                await self.redis.delete(f"{REFRESH_PREFIX}{refresh_data.jti}")
        await self.redis.delete(f"{PROFILE_CACHE_PREFIX}{current_user.user_id}")
        self.db.add(
            AuditLog(
                user_id=current_user.user_id,
                module="auth",
                action="logout",
                resource_id=current_user.user_id,
            )
        )
        await self.db.commit()
        return {"message": "Logged out successfully"}
