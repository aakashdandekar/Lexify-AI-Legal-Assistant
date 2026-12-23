import functools
from collections.abc import Callable
from fastapi import HTTPException, status
from src.utils.redis import redis_client


def rate_limit(
    max_requests: int,
    window_seconds: int,
    scope: str | None = None,
    *,
    on_failure_only: bool = False,
):
    def decorator(func: Callable):
        @functools.wraps(func)
        async def wrapper(*args, **kwargs):
            client = kwargs.get("redis_client") or redis_client
            user = kwargs.get("current_user")
            request = kwargs.get("request")
            payload = kwargs.get("payload")

            if user is not None:
                ident = f"user:{user.user_id}"
            else:
                ip = request.client.host if request and request.client else "unknown"
                email = getattr(payload, "email", None)
                ident = f"{ip}:{email.strip().lower()}" if (on_failure_only and email) else f"ip:{ip}"

            key = f"ratelimit:{scope or func.__name__}:{ident}"

            if on_failure_only:
                if int(await client.get(key) or 0) >= max_requests:
                    ttl = max(1, await client.ttl(key) or window_seconds)
                    raise HTTPException(
                        status_code=status.HTTP_429_TOO_MANY_REQUESTS,
                        detail=f"Too many failed attempts. Try again in {ttl} seconds.",
                        headers={"Retry-After": str(ttl)},
                    )
                try:
                    result = await func(*args, **kwargs)
                except HTTPException as exc:
                    if exc.status_code in (400, 401):
                        if await client.incr(key) == 1:
                            await client.expire(key, window_seconds)
                    raise
                await client.delete(key)
                return result

            count = await client.incr(key)
            if count == 1:
                await client.expire(key, window_seconds)
            if count > max_requests:
                ttl = max(1, await client.ttl(key) or window_seconds)
                raise HTTPException(
                    status_code=status.HTTP_429_TOO_MANY_REQUESTS,
                    detail="Rate limit exceeded. Please retry later.",
                    headers={"Retry-After": str(ttl)},
                )
            return await func(*args, **kwargs)

        return wrapper

    return decorator
