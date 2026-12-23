import os
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from uuid import uuid4
import bcrypt
from cryptography.fernet import Fernet
from dotenv import load_dotenv
from fastapi import Depends, HTTPException, status
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from jose import JWTError, jwt
from redis.asyncio import Redis
from src.utils.redis import get_redis

load_dotenv()

SECRET_KEY = os.getenv("SECRET_KEY", "")
JWT_ALGORITHM = "HS256"
ACCESS_TOKEN_EXPIRE_MINUTES = 15
REFRESH_TOKEN_EXPIRE_DAYS = 7
FERNET_KEY = os.getenv("FERNET_KEY", "")
REVOKED_PREFIX = "auth:revoked:"
REFRESH_PREFIX = "auth:refresh:"
security = HTTPBearer()
fernet = Fernet(FERNET_KEY.encode("utf-8")) if FERNET_KEY else None


@dataclass(frozen=True)
class AuthenticatedUser:
    user_id: str
    jti: str
    exp: int


def hash_password(password: str) -> str:
    return bcrypt.hashpw(password.encode("utf-8"), bcrypt.gensalt()).decode("utf-8")


def verify_password(password: str, hashed: str) -> bool:
    return bcrypt.checkpw(password.encode("utf-8"), hashed.encode("utf-8"))


def create_access_token(user_id: str) -> str:
    if not SECRET_KEY:
        raise RuntimeError("SECRET_KEY is not configured")
    now = datetime.now(tz=timezone.utc)
    exp = now + timedelta(minutes=ACCESS_TOKEN_EXPIRE_MINUTES)
    payload = {
        "sub": user_id,
        "jti": str(uuid4()),
        "type": "access",
        "iat": int(now.timestamp()),
        "exp": int(exp.timestamp()),
    }
    return jwt.encode(payload, SECRET_KEY, algorithm=JWT_ALGORITHM)


def create_refresh_token(user_id: str) -> tuple[str, str, int]:
    if not SECRET_KEY:
        raise RuntimeError("SECRET_KEY is not configured")
    now = datetime.now(tz=timezone.utc)
    exp = now + timedelta(days=REFRESH_TOKEN_EXPIRE_DAYS)
    jti = str(uuid4())
    payload = {
        "sub": user_id,
        "jti": jti,
        "type": "refresh",
        "iat": int(now.timestamp()),
        "exp": int(exp.timestamp()),
    }
    token = jwt.encode(payload, SECRET_KEY, algorithm=JWT_ALGORITHM)
    return token, jti, REFRESH_TOKEN_EXPIRE_DAYS * 86400


def decode_access_token(token: str, expected_type: str = "access") -> AuthenticatedUser:
    if not SECRET_KEY:
        raise RuntimeError("SECRET_KEY is not configured")
    try:
        payload = jwt.decode(token, SECRET_KEY, algorithms=[JWT_ALGORITHM])
        user_id = payload.get("sub")
        jti = payload.get("jti")
        exp = payload.get("exp")
        token_type = payload.get("type", "access")
        if not user_id or not jti or not exp or token_type != expected_type:
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="Invalid token payload",
            )
        return AuthenticatedUser(user_id=str(user_id), jti=str(jti), exp=int(exp))
    except JWTError:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid or expired token",
        )


async def revoke_token(redis_client: Redis, jti: str, exp: int) -> None:
    now_ts = int(datetime.now(tz=timezone.utc).timestamp())
    await redis_client.set(f"{REVOKED_PREFIX}{jti}", "1", ex=max(1, exp - now_ts))


async def get_current_user(
    credentials: HTTPAuthorizationCredentials = Depends(security),
    redis_client: Redis = Depends(get_redis),
) -> AuthenticatedUser:
    user = decode_access_token(credentials.credentials, expected_type="access")
    if await redis_client.exists(f"{REVOKED_PREFIX}{user.jti}"):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Token has been revoked",
        )
    return user


def encrypt_text(plaintext: str) -> bytes:
    if fernet is None:
        raise RuntimeError("FERNET_KEY is not configured")
    return fernet.encrypt(plaintext.encode("utf-8"))


def decrypt_text(ciphertext: bytes) -> str:
    if fernet is None:
        raise RuntimeError("FERNET_KEY is not configured")
    return fernet.decrypt(ciphertext).decode("utf-8")
