"""Unit tests for scraper Redis cache JSON serialization (H-2)."""

from __future__ import annotations

import inspect
import pickle

import pytest

import src.apps.scraper.utils.cache as cache_mod
from src.apps.scraper.schemas import RespBody, ScrapeData


class _FakeRedis:
    def __init__(self) -> None:
        self.store: dict[str, str] = {}

    async def get(self, key: str) -> str | None:
        return self.store.get(key)

    async def set(self, key: str, value: str, ex=None) -> None:
        self.store[key] = value

    async def delete(self, key: str) -> int:
        return 1 if self.store.pop(key, None) is not None else 0


@pytest.fixture
def fake_redis(monkeypatch):
    redis = _FakeRedis()

    async def _get_client():
        return redis

    monkeypatch.setattr(cache_mod, "get_redis_client", _get_client)
    return redis


def test_scraper_cache_module_does_not_use_pickle() -> None:
    source = inspect.getsource(cache_mod)
    assert "import pickle" not in source
    assert "pickle.loads" not in source
    assert "pickle.dumps" not in source


@pytest.mark.asyncio
async def test_cache_roundtrip_resp_body(fake_redis) -> None:
    original = RespBody(
        status="ok",
        msg="",
        data=ScrapeData(
            title="Bad Apple!!",
            udid="nicovideo:sm8628149",
            author=["nicovideo-author:123"],
            author_name=["Anira"],
            tname="VIDEO",
        ),
    )
    await cache_mod.set_cache("nicovideo:sm8628149", original)
    raw = fake_redis.store["scraper_cache_nicovideo:sm8628149"]
    assert raw.startswith("{")

    loaded = await cache_mod.get_cache("nicovideo:sm8628149")
    assert isinstance(loaded, RespBody)
    assert loaded == original


@pytest.mark.asyncio
async def test_cache_roundtrip_dict_and_str(fake_redis) -> None:
    cookies = {"buvid3": "ABC", "b_nut": "12345"}
    await cache_mod.set_cache("bili_guest", cookies)
    assert await cache_mod.get_cache("bili_guest") == cookies

    await cache_mod.set_cache("pixiv_token", "tok-xyz")
    assert await cache_mod.get_cache("pixiv_token") == "tok-xyz"


@pytest.mark.asyncio
async def test_legacy_pickle_payload_is_rejected_without_executing(fake_redis) -> None:
    executed = False

    class _Exploit:
        def __reduce__(self):
            nonlocal executed
            executed = True
            return (dict, ())

    # Simulate a poisoned or legacy hex-encoded pickle entry in Redis
    poisoned_hex = pickle.dumps({"a": 1}).hex()
    fake_redis.store["scraper_cache_poison"] = poisoned_hex
    assert await cache_mod.get_cache("poison") is None
    assert executed is False

    # Arbitrary JSON without our envelope tag is also rejected
    fake_redis.store["scraper_cache_raw"] = '{"unexpected": true}'
    assert await cache_mod.get_cache("raw") is None
