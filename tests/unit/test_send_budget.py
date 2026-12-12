"""Normal send-admission and daily volume-monitoring invariants."""

from __future__ import annotations

from datetime import datetime, timezone
from unittest.mock import AsyncMock

import fakeredis.aioredis
import pytest

from src.common.config import Settings, get_settings
from src.common.crypto import blind_index
from src.common.exceptions import RateLimitError
from src.common.verification.email_code import EmailCodeService
from src.common.verification.send_budget import (
    SEND_COOLDOWN_SECONDS, _daily_window, reserve_send,
)


def test_daily_window_uses_china_midnight():
    assert _daily_window(
        datetime(2026, 1, 1, 15, 59, 59, tzinfo=timezone.utc)
    ) == ("2026-01-01", 1)
    assert _daily_window(
        datetime(2026, 1, 1, 16, tzinfo=timezone.utc)
    ) == ("2026-01-02", 86400)


def test_daily_contact_limit_configuration(monkeypatch):
    monkeypatch.delenv("SEND_CODE_DAILY_CONTACT_LIMIT", raising=False)
    monkeypatch.delenv("ALIYUN_PNVS_INTERVAL", raising=False)
    settings = Settings(_env_file=None)
    assert settings.send_code_daily_contact_limit == 10
    assert settings.aliyun_pnvs_interval == SEND_COOLDOWN_SECONDS == 120
    monkeypatch.setenv("SEND_CODE_DAILY_CONTACT_LIMIT", "12")
    assert Settings(_env_file=None).send_code_daily_contact_limit == 12


@pytest.mark.asyncio
async def test_sms_daily_budget_and_channel_warning(monkeypatch, caplog):
    redis = fakeredis.aioredis.FakeRedis(decode_responses=True)
    monkeypatch.setattr(get_settings(), "sms_daily_send_warning_threshold", 2)
    phone = "13800000000"
    day, _ = _daily_window(datetime.now(timezone.utc))
    prefix = f"sendcode-budget:sms:{day}"
    contact_id = blind_index("phone", phone).hex()
    guard_key = f"sendcode-guard:sms:{contact_id}"

    await reserve_send(redis, "sms", phone)
    assert 0 < await redis.ttl(guard_key) <= 120
    with pytest.raises(RateLimitError):
        await reserve_send(redis, "sms", phone)
    assert await redis.get(f"{prefix}:total") == "1"
    for _ in range(9):
        # Simulate cooldown expiry between ordinary successful requests.
        await redis.delete(guard_key)
        await reserve_send(redis, "sms", phone)

    await redis.delete(guard_key)
    with pytest.raises(RateLimitError) as exc:
        await reserve_send(redis, "sms", phone)
    assert exc.value.details == 429
    assert not await redis.exists(guard_key)
    assert await redis.get(f"{prefix}:contact:{contact_id}") == "10"
    await reserve_send(redis, "sms", "13800000001")
    assert await redis.get(f"{prefix}:total") == "11"
    records = [
        r for r in caplog.records
        if getattr(r, "event", None) == "verification_send_daily_threshold"
    ]
    assert len(records) == 1
    assert records[0].channel == "sms"
    assert records[0].count == 2
    assert phone not in records[0].message


@pytest.mark.asyncio
async def test_custom_contact_limit_is_enforced(monkeypatch):
    redis = fakeredis.aioredis.FakeRedis(decode_responses=True)
    monkeypatch.setattr(get_settings(), "send_code_daily_contact_limit", 1)
    phone = "13800000000"
    contact_id = blind_index("phone", phone).hex()
    await reserve_send(redis, "sms", phone)
    await redis.delete(f"sendcode-guard:sms:{contact_id}")
    with pytest.raises(RateLimitError):
        await reserve_send(redis, "sms", phone)


@pytest.mark.asyncio
async def test_email_failed_provider_attempt_counts_and_alert_disabled(
    monkeypatch, caplog,
):
    index = blind_index("email", "a@example.com").hex()
    redis = fakeredis.aioredis.FakeRedis(decode_responses=True)
    monkeypatch.setattr(
        "src.common.verification.email_code.get_redis", AsyncMock(return_value=redis)
    )
    monkeypatch.setattr(get_settings(), "email_daily_send_warning_threshold", 0)
    smtp = AsyncMock()
    smtp.send_verification_email.side_effect = RuntimeError("smtp failure")
    service = EmailCodeService(smtp_client=smtp)

    with pytest.raises(RuntimeError):
        await service.send("a@example.com")
    with pytest.raises(RateLimitError):
        await service.send("a@example.com")

    day, _ = _daily_window(datetime.now(timezone.utc))
    assert await redis.get(f"sendcode-budget:email:{day}:total") == "1"
    assert not await redis.exists(f"sendcode-budget:email:{day}:alert")
    assert not await redis.exists(f"sendcode-budget:sms:{day}:total")
    assert not await redis.exists(f"email-verify-{index}")
    assert await redis.exists(f"email-verify-guard-{index}")
    assert not [
        r for r in caplog.records
        if getattr(r, "event", None) == "verification_send_daily_threshold"
    ]


@pytest.mark.asyncio
async def test_midnight_resets_daily_budget_but_preserves_cooldown(monkeypatch):
    redis = fakeredis.aioredis.FakeRedis(decode_responses=True)
    window = ("2026-01-01", 1)
    monkeypatch.setattr(
        "src.common.verification.send_budget._daily_window",
        lambda now: window,
    )
    phone = "13800000000"
    contact_id = blind_index("phone", phone).hex()
    guard_key = f"sendcode-guard:sms:{contact_id}"
    await reserve_send(redis, "sms", phone)

    window = ("2026-01-02", 86400)
    with pytest.raises(RateLimitError):
        await reserve_send(redis, "sms", phone)
    assert not await redis.exists("sendcode-budget:sms:2026-01-02:total")

    # The customer's resend interval expires after midnight.
    await redis.delete(guard_key)
    await reserve_send(redis, "sms", phone)
    assert await redis.get("sendcode-budget:sms:2026-01-02:total") == "1"
    assert await redis.get(
        f"sendcode-budget:sms:2026-01-02:contact:{contact_id}"
    ) == "1"
