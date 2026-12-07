"""_build_client_env: server UA from header + whitelisted client env (B-046)."""

from types import SimpleNamespace

import pytest

from src.api.graphql.resolvers.submit_bridge import _build_client_env


def _info(ua: str | None):
    headers = {"user-agent": ua} if ua is not None else {}
    request = SimpleNamespace(headers=headers)
    return SimpleNamespace(context={"request": request})


def test_ua_from_header_and_client_keys_merged():
    raw = '{"tz": "Asia/Shanghai", "screen": "1920x1080@2", "lang": "zh-CN"}'
    env = _build_client_env(_info("Mozilla/5.0 ..."), raw)
    assert env == {
        "ua": "Mozilla/5.0 ...",
        "tz": "Asia/Shanghai",
        "screen": "1920x1080@2",
        "lang": "zh-CN",
    }


def test_only_whitelisted_keys_kept():
    raw = '{"tz": "UTC", "evil": "drop me", "cookie": "secret"}'
    env = _build_client_env(_info("UA"), raw)
    assert env == {"ua": "UA", "tz": "UTC"}


def test_api_bot_no_client_env_still_records_ua():
    """A scripted client that sends no clientEnv still gets its UA captured."""
    env = _build_client_env(_info("python-requests/2.31"), None)
    assert env == {"ua": "python-requests/2.31"}


def test_missing_ua_and_env_is_none():
    assert _build_client_env(_info(None), None) is None


def test_malformed_json_ignored_keeps_ua():
    env = _build_client_env(_info("UA"), "{not valid json")
    assert env == {"ua": "UA"}


def test_oversized_env_ignored():
    env = _build_client_env(_info("UA"), '{"tz":"' + "x" * 5000 + '"}')
    assert env == {"ua": "UA"}  # >2048 → client part dropped


def test_values_truncated():
    env = _build_client_env(_info("U" * 1000), '{"tz":"' + "z" * 500 + '"}')
    assert len(env["ua"]) == 512
    assert len(env["tz"]) == 128


def test_rest_and_graphql_normalize_common_metadata():
    from src.apps.submit.metadata import build_client_env
    from src.apps.submit.schemas import SubmitMetadata

    raw = {"tz": "UTC", "screen": "1920x1080@1", "lang": "zh-CN"}
    rest = SubmitMetadata(
        additional_fingreprint="device-123",
        fill_duration_ms=42000,
        client_env=raw,
    )
    assert rest.additional_fingreprint == "device-123"
    assert rest.fill_duration_ms == 42000
    assert build_client_env(rest.client_env, "UA") == _build_client_env(
        _info("UA"), '{"tz":"UTC","screen":"1920x1080@1","lang":"zh-CN"}',
    )


def test_optional_metadata_ignores_invalid_values():
    from src.apps.submit.metadata import build_client_env
    from src.apps.submit.schemas import SubmitMetadata

    rest = SubmitMetadata(
        additional_fingreprint="d" * 1025,
        fill_duration_ms=-1,
        client_env={"tz": 17, "screen": ["1920", "1080"], "lang": "en"},
    )
    assert rest.additional_fingreprint is None
    assert rest.fill_duration_ms is None
    assert build_client_env(rest.client_env, "UA") == {"ua": "UA", "lang": "en"}
    assert SubmitMetadata(fill_duration_ms=True).fill_duration_ms is None
    assert SubmitMetadata(fill_duration_ms=2**31).fill_duration_ms is None


@pytest.mark.asyncio
async def test_rest_binds_request_metadata(monkeypatch):
    import importlib

    from src.apps.submit.schemas import SubmitMetadata

    router = importlib.import_module("src.apps.submit.router")
    claims = SimpleNamespace(user_id="user-7")

    async def verify(*args, **kwargs):
        return claims

    monkeypatch.setattr(router, "_verify_vote_token", verify)
    meta = SubmitMetadata(client_env={"tz": "UTC"})
    request = SimpleNamespace(headers={"user-agent": "UA"})
    assert await router._bind_submit_identity(
        meta, "127.0.0.1", None, request
    ) is claims
    assert meta.vote_id == "user-7"
    assert meta.user_ip == "127.0.0.1"
    assert meta.client_env == {"ua": "UA", "tz": "UTC"}
