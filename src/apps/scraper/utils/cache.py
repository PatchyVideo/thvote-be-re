"""Scraper Redis cache module.

Provides caching functionality for scraper results using Redis.
"""

from __future__ import annotations

import json
from datetime import timedelta
from typing import Any

from pydantic import ValidationError

from src.apps.scraper.schemas import RespBody
from src.common.middleware.rate_limit import get_redis_client


CACHE_PREFIX = "scraper_cache_"
RATE_LIMIT_PREFIX = "scraper_rate_limit_"

_TYPE_RESP_BODY = "RespBody"
_TYPE_JSON = "json"


def _serialize_cache_value(value: Any) -> str:
    """Serialize allowed scraper cache values to JSON (never pickle)."""
    if isinstance(value, RespBody):
        envelope = {
            "__cache_type__": _TYPE_RESP_BODY,
            "data": value.model_dump(mode="json"),
        }
    else:
        envelope = {"__cache_type__": _TYPE_JSON, "data": value}
    return json.dumps(envelope, ensure_ascii=False, separators=(",", ":"))


def _deserialize_cache_value(raw: str | bytes) -> Any | None:
    """Deserialize a JSON cache envelope; reject legacy pickle or unknown payloads."""
    if isinstance(raw, bytes):
        raw = raw.decode("utf-8")
    obj = json.loads(raw)
    if not isinstance(obj, dict):
        return None
    cache_type = obj.get("__cache_type__")
    if cache_type == _TYPE_RESP_BODY:
        return RespBody.model_validate(obj.get("data"))
    if cache_type == _TYPE_JSON:
        return obj.get("data")
    return None


async def get_cache(key: str) -> Any | None:
    """Get value from Redis cache.

    Args:
        key: Cache key (without prefix)

    Returns:
        Cached value or None if not found or invalid
    """
    redis = await get_redis_client()
    full_key = f"{CACHE_PREFIX}{key}"
    value = await redis.get(full_key)
    if value:
        try:
            return _deserialize_cache_value(value)
        except (ValueError, TypeError, ValidationError, UnicodeDecodeError):
            return None
    return None


async def set_cache(
    key: str,
    value: Any,
    ex: timedelta | None = None,
) -> None:
    """Set value to Redis cache.

    Args:
        key: Cache key (without prefix)
        value: Value to cache (RespBody or JSON-serializable object)
        ex: Expiration time
    """
    redis = await get_redis_client()
    full_key = f"{CACHE_PREFIX}{key}"
    serialized = _serialize_cache_value(value)
    if ex:
        await redis.set(full_key, serialized, ex=ex)
    else:
        await redis.set(full_key, serialized)


async def del_cache(key: str) -> int:
    """Delete a key from cache.

    Args:
        key: Cache key (without prefix)

    Returns:
        Number of keys deleted
    """
    redis = await get_redis_client()
    full_key = f"{CACHE_PREFIX}{key}"
    return await redis.delete(full_key)


async def get_rate_limit_last(site: str) -> float | None:
    """Get the last request timestamp for rate limiting.

    Args:
        site: Site name for rate limiting

    Returns:
        Last request timestamp or None
    """
    redis = await get_redis_client()
    key = f"{RATE_LIMIT_PREFIX}{site}"
    value = await redis.get(key)
    return float(value) if value else None


async def set_rate_limit_last(site: str, timestamp: float) -> None:
    """Set the last request timestamp for rate limiting.

    Args:
        site: Site name for rate limiting
        timestamp: Request timestamp
    """
    redis = await get_redis_client()
    key = f"{RATE_LIMIT_PREFIX}{site}"
    await redis.set(key, str(timestamp))


async def clean_scraper_cache() -> int:
    """Clean all scraper cache entries.

    Returns:
        Number of keys deleted
    """
    redis = await get_redis_client()
    count = 0
    async for key in redis.scan_iter(match=f"{CACHE_PREFIX}*"):
        await redis.delete(key)
        count += 1
    return count
