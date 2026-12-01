"""Unit tests for default-on CAPTCHA gate and startup security checks (S-2)."""

from __future__ import annotations

import logging
from types import SimpleNamespace

import pytest

from src.common.config import Settings
from src.main import validate_startup_security


def _make_settings(**overrides) -> SimpleNamespace:
    base = dict(
        aliyun_captcha_enabled=True,
        aliyun_captcha_access_key_id="ak-id",
        aliyun_captcha_access_key_secret="ak-secret",
        aliyun_captcha_scene_id_send_code="scene-1",
        aliyun_captcha_fail_mode="closed",
        jwt_algorithm="HS256",
        jwt_secret_key="a" * 32,
        jwt_secret_key_file=None,
        admin_secret="b" * 32,
        admin_allowed_ips=["10.0.0.1"],
        cors_allowed_origins=["https://v12.touhou.vote"],
    )
    base.update(overrides)
    return SimpleNamespace(**base)


def test_settings_defaults_captcha_enabled_and_fail_closed(monkeypatch) -> None:
    monkeypatch.delenv("ALIYUN_CAPTCHA_ENABLED", raising=False)
    monkeypatch.delenv("ALIYUN_CAPTCHA_FAIL_MODE", raising=False)
    s = Settings(_env_file=None)
    assert s.aliyun_captcha_enabled is True
    assert s.aliyun_captcha_fail_mode == "closed"


def test_startup_gate_blocks_when_captcha_enabled_but_credentials_missing() -> None:
    s = _make_settings(
        aliyun_captcha_enabled=True,
        aliyun_captcha_access_key_id=None,
        aliyun_captcha_scene_id_send_code="",
    )
    with pytest.raises(RuntimeError, match="ALIYUN_CAPTCHA_ACCESS_KEY_ID"):
        validate_startup_security(s)


def test_startup_gate_passes_quietly_when_production_hardened(caplog) -> None:
    with caplog.at_level(logging.WARNING):
        validate_startup_security(_make_settings())
    assert not [r for r in caplog.records if "SECURITY WARNING" in r.message]


def test_startup_gate_warns_loudly_on_disabled_captcha_and_weak_settings(
    caplog,
) -> None:
    s = _make_settings(
        aliyun_captcha_enabled=False,
        jwt_secret_key="short",
        admin_secret="abc123",
        admin_allowed_ips=[],
        cors_allowed_origins=["*"],
    )
    with caplog.at_level(logging.WARNING):
        validate_startup_security(s)
    joined = "\n".join(r.message for r in caplog.records)
    assert "ALIYUN_CAPTCHA_ENABLED=false" in joined
    assert "JWT_SECRET_KEY" in joined
    assert "ADMIN_SECRET" in joined
    assert "ADMIN_ALLOWED_IPS" in joined
    assert "CORS_ALLOWED_ORIGINS" in joined
