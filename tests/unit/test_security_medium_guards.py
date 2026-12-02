"""Unit tests for M-3 (SSO state), M-4 (scraper SSRF/size), M-5 (admin 429), M-6."""

from __future__ import annotations

from urllib.parse import parse_qs, urlparse

import httpx
import pytest
from fastapi.testclient import TestClient

from src.apps.admin import deps as admin_deps
from src.apps.scraper.utils import network as scraper_net
from src.apps.user import router as user_router
from src.common import config as config_module
from src.common.redis import get_redis
from src.main import create_app


class _FakeRedis:
    def __init__(self) -> None:
        self.store: dict[str, str] = {}

    async def set(self, key: str, value: str, ex=None) -> None:
        self.store[key] = value

    async def get(self, key: str) -> str | None:
        return self.store.get(key)

    async def delete(self, key: str) -> int:
        return 1 if self.store.pop(key, None) is not None else 0

    async def incr(self, key: str) -> int:
        nxt = int(self.store.get(key, "0")) + 1
        self.store[key] = str(nxt)
        return nxt

    async def expire(self, key: str, ttl: int) -> bool:
        return True


@pytest.fixture(autouse=True)
def _restore_settings():
    yield
    config_module.reload_settings()


# ── M-3: SSO one-time state verification ────────────────────────────────────


@pytest.mark.asyncio
async def test_sso_state_is_required_and_single_use(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("NACOS_ENABLED", "false")
    monkeypatch.setenv("QQ_APP_ID", "qq-app-1")
    monkeypatch.setenv("QQ_APP_SECRET", "qq-secret-1")
    monkeypatch.setenv("SSO_CALLBACK_BASE_URL", "https://api.touhou.vote")
    config_module.reload_settings()

    fake_redis = _FakeRedis()
    app = create_app()
    app.dependency_overrides[get_redis] = lambda: fake_redis

    async def _fake_exchange(code, app_id, app_secret, redirect_uri):
        return "openid-123"

    monkeypatch.setattr(
        "src.apps.user.sso_clients.qq_exchange_code", _fake_exchange
    )

    client = TestClient(app)

    # Missing or forged state is rejected before touching upstream OAuth
    r_missing = client.get("/api/v1/user/sso/qq/callback?code=abc")
    assert r_missing.status_code == 400
    assert r_missing.json()["detail"]["code"] == "INVALID_SSO_STATE"

    r_forged = client.get("/api/v1/user/sso/qq/callback?code=abc&state=forged")
    assert r_forged.status_code == 400
    assert r_forged.json()["detail"]["code"] == "INVALID_SSO_STATE"

    # Issue a valid state via /authorize, consume once, replay fails
    r_auth = client.get("/api/v1/user/sso/qq/authorize", follow_redirects=False)
    assert r_auth.status_code == 302
    state = parse_qs(urlparse(r_auth.headers["location"]).query)["state"][0]

    r_ok = client.get(f"/api/v1/user/sso/qq/callback?code=abc&state={state}")
    assert r_ok.status_code == 200
    assert r_ok.json()["sid"]

    r_replay = client.get(f"/api/v1/user/sso/qq/callback?code=abc&state={state}")
    assert r_replay.status_code == 400
    assert r_replay.json()["detail"]["code"] == "INVALID_SSO_STATE"
    assert user_router is not None


# ── M-4: Scraper SSRF + bounded response size ───────────────────────────────


@pytest.mark.parametrize(
    "bad_url",
    [
        "file:///etc/passwd",
        "http://localhost:8848/nacos",
        "http://127.0.0.1:18000/health",
        "http://169.254.169.254/latest/meta-data/",
        "http://10.0.0.5/internal",
        "http://192.168.1.1/",
        "http://[::1]:8000/",
    ],
)
def test_scraper_blocks_disallowed_outbound_urls(bad_url: str) -> None:
    with pytest.raises(ValueError):
        scraper_net.assert_safe_outbound_url(bad_url)


@pytest.mark.asyncio
async def test_scraper_send_bounded_caps_size_and_blocks_internal_redirect() -> None:
    def _handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/huge":
            return httpx.Response(200, content=b"x" * 2048)
        if request.url.path == "/redir-internal":
            return httpx.Response(
                302, headers={"Location": "http://127.0.0.1:8848/secret"}
            )
        return httpx.Response(200, content=b'{"ok":true}')

    transport = httpx.MockTransport(_handler)
    async with httpx.AsyncClient(transport=transport, follow_redirects=False) as cli:
        ok = await scraper_net._send_bounded(
            cli,
            "GET",
            "https://93.184.216.34/ok",
            timeout=5.0,
            follow_redirects=True,
            max_bytes=1024,
        )
        assert ok.json() == {"ok": True}

        with pytest.raises(ValueError, match="exceeds max allowed size"):
            await scraper_net._send_bounded(
                cli,
                "GET",
                "https://93.184.216.34/huge",
                timeout=5.0,
                follow_redirects=True,
                max_bytes=1024,
            )

        with pytest.raises(ValueError, match="Disallowed non-public IP"):
            await scraper_net._send_bounded(
                cli,
                "GET",
                "https://93.184.216.34/redir-internal",
                timeout=5.0,
                follow_redirects=True,
                max_bytes=1024,
            )


# ── M-5: Admin auth failure rate limiting ───────────────────────────────────


@pytest.mark.asyncio
async def test_admin_auth_rate_limits_repeated_failures(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("NACOS_ENABLED", "false")
    monkeypatch.setenv("ADMIN_SECRET", "s" * 32)
    config_module.reload_settings()

    fake_redis = _FakeRedis()

    async def _get_fake_redis():
        return fake_redis

    monkeypatch.setattr(admin_deps.common_redis, "get_redis", _get_fake_redis)

    app = create_app()
    client = TestClient(app)

    for _ in range(admin_deps._ADMIN_AUTH_FAIL_MAX):
        r = client.post(
            "/admin/reload-config", headers={"X-Admin-Secret": "wrong-secret"}
        )
        assert r.status_code == 403

    r_blocked = client.post(
        "/admin/reload-config", headers={"X-Admin-Secret": "wrong-secret"}
    )
    assert r_blocked.status_code == 429
    assert r_blocked.json()["detail"] == "TOO_MANY_FAILED_ATTEMPTS"


# ── M-6: CORS wildcard must not set allow_credentials=True ──────────────────


def test_cors_wildcard_disables_credentials_and_explicit_origin_allows(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("NACOS_ENABLED", "false")
    monkeypatch.setenv("CORS_ALLOWED_ORIGINS", '["*"]')
    config_module.reload_settings()
    c_wild = TestClient(create_app())
    r_wild = c_wild.options(
        "/health",
        headers={
            "Origin": "https://evil.example",
            "Access-Control-Request-Method": "GET",
        },
    )
    assert r_wild.headers.get("access-control-allow-credentials") != "true"

    monkeypatch.setenv("CORS_ALLOWED_ORIGINS", '["https://v12.touhou.vote"]')
    config_module.reload_settings()
    c_strict = TestClient(create_app())
    r_strict = c_strict.options(
        "/health",
        headers={
            "Origin": "https://v12.touhou.vote",
            "Access-Control-Request-Method": "GET",
        },
    )
    assert r_strict.headers.get("access-control-allow-credentials") == "true"
    assert (
        r_strict.headers.get("access-control-allow-origin")
        == "https://v12.touhou.vote"
    )
