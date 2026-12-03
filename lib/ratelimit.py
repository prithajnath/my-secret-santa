"""
Fixed-window rate limits and a small JSON cache, both in Redis (the Celery broker).

If Redis is missing or down, limits are not enforced (fail open) and the cache misses,
so an outage degrades protection rather than taking the API down with it.
"""

import json
import logging
import os
import time

import redis
from flask import request

logger = logging.getLogger(__name__)

_client = None


def get_redis():
    global _client
    if _client is None and os.getenv("CELERY_BROKER_URL"):
        _client = redis.Redis.from_url(
            os.getenv("CELERY_BROKER_URL"), socket_timeout=0.5, socket_connect_timeout=0.5
        )
    return _client


def client_ip():
    """
    The caller's IP. Production sits behind Cloudflare, which sets CF-Connecting-IP;
    nginx sets X-Real-IP. These headers are only trustworthy while the origin can't be
    reached except through Cloudflare (see security audit finding 2).
    """
    return (
        request.headers.get("CF-Connecting-IP")
        or request.headers.get("X-Real-IP")
        or request.remote_addr
        or "unknown"
    ).strip()


def hit(bucket, key, limit, window_seconds):
    """
    Count one request against `limit` per `window_seconds`.

    Returns None if allowed, or the number of seconds until the window resets.
    """
    client = get_redis()
    if client is None:
        return None
    window = int(time.time()) // window_seconds
    redis_key = f"rl:{bucket}:{key}:{window}"
    try:
        pipe = client.pipeline()
        pipe.incr(redis_key)
        pipe.expire(redis_key, window_seconds)
        count, _ = pipe.execute()
    except redis.RedisError:
        logger.warning("Rate limit check skipped: Redis unavailable")
        return None
    if count > limit:
        return window_seconds - int(time.time()) % window_seconds
    return None


def cache_get(key):
    client = get_redis()
    if client is None:
        return None
    try:
        value = client.get(key)
        return json.loads(value) if value else None
    except (redis.RedisError, ValueError):
        return None


def cache_set(key, value, ttl_seconds):
    client = get_redis()
    if client is None:
        return
    try:
        client.setex(key, ttl_seconds, json.dumps(value))
    except redis.RedisError:
        pass
