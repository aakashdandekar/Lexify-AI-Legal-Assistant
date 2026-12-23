import json
from fastapi import HTTPException, status
from redis.asyncio import Redis
from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession

from src.authmodule.model import User
from src.authmodule.service import PROFILE_CACHE_PREFIX
from src.chatmodule.model import ChatSession
from src.documentsmodule.model import LegalDocument
from src.usersmodule.model import AuditLog, Client
from src.usersmodule.schema import (
    AuditLogResponse,
    ClientCreate,
    ClientResponse,
    ProfileResponse,
    UpdateProfileRequest,
)
from src.utils.security import AuthenticatedUser, revoke_token

class UserService:
    def __init__(self, db: AsyncSession, redis_client: Redis | None = None) -> None:
        self.db = db
        self.redis = redis_client
        self.cache_ttl = 3600

    async def get_profile(self, user_id: str) -> ProfileResponse:
        cache_key = f"{PROFILE_CACHE_PREFIX}{user_id}"
        if self.redis is not None:
            raw = await self.redis.get(cache_key)
            if raw:
                return ProfileResponse.model_validate(json.loads(raw))

        result = await self.db.execute(select(User).where(User.id == user_id))
        user = result.scalar_one_or_none()
        if not user:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="User not found")

        profile = ProfileResponse(
            id=user.id,
            name=user.name,
            email=user.email,
            access_tier=user.access_tier,
            created_at=user.created_at,
        )
        if self.redis is not None:
            await self.redis.set(
                cache_key,
                profile.model_dump_json(),
                ex=self.cache_ttl,
            )
        return profile

    async def update_profile(self, user_id: str, payload: UpdateProfileRequest) -> ProfileResponse:
        result = await self.db.execute(select(User).where(User.id == user_id))
        user = result.scalar_one_or_none()
        if not user:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="User not found")

        user.name = payload.name.strip()
        self.db.add(
            AuditLog(user_id=user_id, module="users", action="update_profile", resource_id=user_id)
        )
        await self.db.commit()
        await self.db.refresh(user)
        if self.redis is not None:
            await self.redis.delete(f"{PROFILE_CACHE_PREFIX}{user_id}")

        return ProfileResponse(
            id=user.id,
            name=user.name,
            email=user.email,
            access_tier=user.access_tier,
            created_at=user.created_at,
        )

    async def create_client(self, user_id: str, payload: ClientCreate) -> ClientResponse:
        client = Client(
            user_id=user_id,
            name=payload.name.strip(),
            matter_ref=payload.matter_ref.strip() if payload.matter_ref else None,
            notes=payload.notes.strip() if payload.notes else None,
        )
        self.db.add(client)
        await self.db.flush()
        self.db.add(
            AuditLog(user_id=user_id, module="users", action="create_client", resource_id=client.id)
        )
        await self.db.commit()
        await self.db.refresh(client)
        return ClientResponse(
            id=client.id,
            name=client.name,
            matter_ref=client.matter_ref,
            notes=client.notes,
            created_at=client.created_at,
        )

    async def list_clients(self, user_id: str) -> list[ClientResponse]:
        result = await self.db.execute(
            select(Client).where(Client.user_id == user_id).order_by(Client.created_at.desc())
        )
        return [
            ClientResponse(
                id=c.id,
                name=c.name,
                matter_ref=c.matter_ref,
                notes=c.notes,
                created_at=c.created_at,
            )
            for c in result.scalars().all()
        ]

    async def delete_client(self, user_id: str, client_id: str) -> dict[str, str]:
        result = await self.db.execute(
            delete(Client).where(Client.id == client_id, Client.user_id == user_id)
        )
        if result.rowcount == 0:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Client not found")
        self.db.add(
            AuditLog(user_id=user_id, module="users", action="delete_client", resource_id=client_id)
        )
        await self.db.commit()
        return {"message": "Client deleted"}

    async def list_audit_logs(self, user_id: str, limit: int = 50) -> list[AuditLogResponse]:
        result = await self.db.execute(
            select(AuditLog)
            .where(AuditLog.user_id == user_id)
            .order_by(AuditLog.created_at.desc())
            .limit(limit)
        )
        return [
            AuditLogResponse(
                id=row.id,
                module=row.module,
                action=row.action,
                resource_id=row.resource_id,
                model_version=row.model_version,
                metadata=row.metadata_json,
                created_at=row.created_at,
            )
            for row in result.scalars().all()
        ]

    async def delete_account(self, current_user: AuthenticatedUser) -> dict[str, str]:
        uid = current_user.user_id

        session_rows = await self.db.execute(
            select(ChatSession.id).where(ChatSession.user_id == uid)
        )
        session_ids = [row[0] for row in session_rows.all()]

        await self.db.execute(delete(ChatSession).where(ChatSession.user_id == uid))
        await self.db.execute(delete(LegalDocument).where(LegalDocument.user_id == uid))
        await self.db.execute(delete(Client).where(Client.user_id == uid))
        await self.db.execute(delete(AuditLog).where(AuditLog.user_id == uid))
        result = await self.db.execute(delete(User).where(User.id == uid))
        if result.rowcount == 0:
            await self.db.rollback()
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="User not found")
        await self.db.commit()

        if self.redis is not None:
            await revoke_token(self.redis, current_user.jti, current_user.exp)
            await self.redis.delete(
                f"{PROFILE_CACHE_PREFIX}{uid}",
                *[f"chat:session:{sid}" for sid in session_ids],
            )

        return {"message": "Account and all associated data permanently deleted"}
