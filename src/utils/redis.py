import os
from dotenv import load_dotenv
from redis.asyncio import Redis, from_url

load_dotenv()

REDIS_URL = os.getenv("REDIS_URL", "redis://redis:6379/0")
redis_client = from_url(REDIS_URL, decode_responses=True)


def get_redis() -> Redis:
    return redis_client
