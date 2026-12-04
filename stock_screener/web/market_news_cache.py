"""Share news fetches across the API and background report workers."""
from functools import lru_cache
import json
import os

from redis import Redis
from redis.exceptions import LockError, RedisError


@lru_cache(maxsize=1)
def _redis(url):
    return Redis.from_url(url, socket_connect_timeout=1, socket_timeout=1)


def news_redis():
    url = os.getenv("REDIS_URL", "").strip()
    try:
        return _redis(url) if url else None
    except (ValueError, RedisError):
        return None


def shared_feed(redis, key, load, unavailable, *, success_ttl, failure_ttl):
    if redis is None:
        return load()
    result = None
    try:
        value = redis.get(key)
        if value is not None:
            return json.loads(value)
        with redis.lock(key + ":refresh", timeout=25, blocking_timeout=14):
            value = redis.get(key)
            if value is not None:
                return json.loads(value)
            result = load()
            ttl = success_ttl if result["status"] == "ok" else failure_ttl
            redis.setex(key, ttl, json.dumps(result, ensure_ascii=False))
    except (RedisError, ValueError) as exc:
        if result is None:
            result = unavailable() if isinstance(exc, LockError) else load()
    return result
