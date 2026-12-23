import functools, hashlib, os
from collections.abc import Callable
from typing import Any
from dotenv import load_dotenv
from fastapi import HTTPException, Request, status
from redis.asyncio import Redis, from_url

load_dotenv()

REDIS_URL = os.getenv("REDIS_URL", "redis://redis:6379/0")
redis_client = from_url(REDIS_URL, decode_responses=True)


def get_redis() -> Redis:
    return redis_client


def rate_limit(
    max_requests: int,
    window_seconds: int,
    scope: str | None = None,
    *,
    on_failure_only: bool = False,
    key_builder: Callable[[dict[str, Any]], str] | None = None,
    failure_statuses: tuple[int, ...] = (400, 401),
):
    def decorator(func: Callable):
        effective_scope = scope or func.__name__

        @functools.wraps(func)
        async def wrapper(*args, **kwargs):
            request = next(
                (v for v in (*kwargs.values(), *args) if isinstance(v, Request)),
                None,
            )
            client = next(
                (
                    v
                    for v in (*kwargs.values(), *args)
                    if v is not None
                    and all(hasattr(v, attr) for attr in ("get", "incr", "expire", "delete", "ttl"))
                ),
                None,
            ) or redis_client

            current_user = kwargs.get("current_user")
            user_id = getattr(current_user, "user_id", None)
            if key_builder is not None:
                identifier = key_builder(kwargs)
            elif user_id:
                identifier = f"user:{user_id}"
            elif request is not None:
                auth = request.headers.get("authorization", "")
                if auth.lower().startswith("bearer "):
                    digest = hashlib.sha256(auth[7:].strip().encode("utf-8")).hexdigest()[:16]
                    identifier = f"tok:{digest}"
                else:
                    identifier = f"ip:{request.client.host if request.client else 'unknown'}"
            else:
                identifier = "unknown"

            redis_key = f"ratelimit:{effective_scope}:{identifier}"

            if on_failure_only:
                raw_count = await client.get(redis_key)
                current_failures = int(raw_count) if raw_count else 0
                if current_failures >= max_requests:
                    ttl = await client.ttl(redis_key)
                    retry_after = max(1, ttl if ttl and ttl > 0 else window_seconds)
                    raise HTTPException(
                        status_code=status.HTTP_429_TOO_MANY_REQUESTS,
                        detail=f"Too many failed attempts. Try again in {retry_after} seconds.",
                        headers={"Retry-After": str(retry_after)},
                    )
                try:
                    result = await func(*args, **kwargs)
                except HTTPException as exc:
                    if exc.status_code in failure_statuses:
                        count = await client.incr(redis_key)
                        if count == 1:
                            await client.expire(redis_key, window_seconds)
                    raise
                await client.delete(redis_key)
                return result

            count = await client.incr(redis_key)
            if count == 1:
                await client.expire(redis_key, window_seconds)
            if count > max_requests:
                ttl = await client.ttl(redis_key)
                retry_after = max(1, ttl if ttl and ttl > 0 else window_seconds)
                raise HTTPException(
                    status_code=status.HTTP_429_TOO_MANY_REQUESTS,
                    detail="Rate limit exceeded. Please retry later.",
                    headers={"Retry-After": str(retry_after)},
                )
            return await func(*args, **kwargs)

        return wrapper

    return decorator
