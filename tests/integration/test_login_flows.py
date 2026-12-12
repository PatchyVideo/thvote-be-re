"""End-to-end-ish login tests against an in-memory sqlite + fakeredis.

Aliyun is mocked at the client level (see conftest.fake_pnvs / fake_smtp).
"""

from __future__ import annotations

import pytest
from sqlalchemy import select

from src.apps.user.schemas import (
    LoginEmailPasswordRequest,
    LoginEmailRequest,
    LoginPhoneRequest,
    Meta,
    SendEmailCodeRequest,
    SendSmsCodeRequest,
)
from src.common.crypto import blind_index
from src.common.exceptions import RateLimitError, ValidationError
from src.db_model.activity_log import ActivityLog
from src.db_model.user import User
from tests.helpers.users import email_code_key


@pytest.mark.asyncio
async def test_send_email_code_writes_redis_and_logs(user_service, patch_redis, session_maker):
    index = blind_index("email", "alice@example.com").hex()
    await user_service.send_email_code(
        SendEmailCodeRequest(email="alice@example.com", meta=Meta(user_ip="1.1.1.1"))
    )

    code = await patch_redis.get(f"email-verify-{index}")
    assert code is not None and code.isdigit() and len(code) == 6
    guard = await patch_redis.get(f"email-verify-guard-{index}")
    assert guard == "guard"

    # Audit row exists
    async with session_maker() as s:
        rows = (await s.execute(select(ActivityLog))).scalars().all()
    assert any(r.event_type == "send_email" for r in rows)


@pytest.mark.asyncio
async def test_send_email_code_guard_blocks_duplicate(user_service, session, patch_redis, monkeypatch):
    index = blind_index("email", "alice@example.com").hex()
    from src.common.config import get_settings
    from src.db_model import SecurityEvent

    monkeypatch.setattr(get_settings(), "send_code_daily_contact_limit", 1)
    req = SendEmailCodeRequest(email="alice@example.com", meta=Meta())
    await user_service.send_email_code(req)
    with pytest.raises(RateLimitError):
        await user_service.send_email_code(req)
    await patch_redis.delete(f"email-verify-guard-{index}")
    with pytest.raises(RateLimitError):
        await user_service.send_email_code(req)
    assert sorted((e.outcome, e.reason_code) for e in await session.scalars(select(SecurityEvent))) == [
        ("accepted", None), ("rejected", "SEND_COOLDOWN"), ("rejected", "SEND_DAILY_LIMIT"),
    ]


@pytest.mark.asyncio
async def test_login_email_creates_new_user_then_logs_existing(user_service, patch_redis, session):
    # Simulate the code being sent
    await patch_redis.set(email_code_key("bob@example.com"), "111111", ex=3600)

    response = await user_service.login_with_email_code(
        LoginEmailRequest(
            email="bob@example.com",
            nickname="bob",
            verify_code="111111",
            meta=Meta(user_ip="2.2.2.2"),
        )
    )
    assert response.user.email == "bob@example.com"
    assert response.user.username == "bob"
    assert response.session_token  # non-empty
    assert response.user.password is False  # never set a password

    # Second login: must reuse the same user_id
    await patch_redis.set(email_code_key("bob@example.com"), "222222", ex=3600)
    response2 = await user_service.login_with_email_code(
        LoginEmailRequest(
            email="bob@example.com",
            nickname="ignored",
            verify_code="222222",
            meta=Meta(),
        )
    )
    assert response2.user.email == "bob@example.com"
    from src.db_model import SecurityEvent

    events = (await session.scalars(select(SecurityEvent))).all()
    assert sorted(e.event_type for e in events) == ["auth_login", "auth_register"]
    assert all(e.outcome == "accepted" for e in events)
    assert events[0].user_id == events[1].user_id == await session.scalar(select(User.id))


@pytest.mark.asyncio
async def test_login_email_wrong_code_rejected(user_service, patch_redis):
    await patch_redis.set(email_code_key("x@example.com"), "111111", ex=3600)
    with pytest.raises(ValidationError):
        await user_service.login_with_email_code(
            LoginEmailRequest(
                email="x@example.com",
                verify_code="222222",
                meta=Meta(),
            )
        )


@pytest.mark.asyncio
async def test_login_phone_creates_user_via_pnvs(user_service, fake_pnvs):
    req = SendSmsCodeRequest(phone="13800000001", meta=Meta())
    await user_service.send_sms_code(req)
    fake_pnvs.send_sms_verify_code.assert_awaited_once()

    response = await user_service.login_with_phone_code(
        LoginPhoneRequest(
            phone="13800000001",
            nickname="carol",
            verify_code="999999",
            meta=Meta(),
        )
    )
    fake_pnvs.check_sms_verify_code.assert_awaited_once()
    assert response.user.phone == "13800000001"


@pytest.mark.asyncio
async def test_login_email_password_rejects_unknown_account(user_service):
    with pytest.raises(ValidationError):
        await user_service.login_with_email_password(
            LoginEmailPasswordRequest(
                email="ghost@example.com",
                password="anything",
                meta=Meta(),
            )
        )


@pytest.mark.asyncio
async def test_failed_auth_attempts_are_not_deduplicated(user_service, session, monkeypatch):
    from unittest.mock import AsyncMock
    from src.db_model import SecurityEvent

    meta = Meta(user_ip="::ffff:192.0.2.7", additional_fingureprint="device")
    req = SendEmailCodeRequest(email="Alice@example.com", meta=meta)
    monkeypatch.setattr(user_service, "captcha_service", AsyncMock())
    user_service.captcha_service.verify_or_raise.side_effect = ValidationError(
        "CAPTCHA_FAILED", details=400, upstream_response_string="private"
    )
    with pytest.raises(ValidationError):
        await user_service.send_email_code(req)
    for _ in range(2):
        with pytest.raises(ValidationError):
            await user_service.login_with_email_code(LoginEmailRequest(
                email=req.email, verify_code="123456", meta=meta,
            ))
    events = (await session.scalars(select(SecurityEvent))).all()
    assert sorted((e.event_type, e.reason_code) for e in events) == [
        ("auth_captcha", "CAPTCHA_FAILED"), ("auth_login", "INCORRECT_VERIFY_CODE"),
        ("auth_login", "INCORRECT_VERIFY_CODE"),
    ]
    assert all(e.outcome == "rejected" and e.device_id == "device"
               and e.ip_prefix == "192.0.2.0/24"
               and e.contact_idx == blind_index("email", "alice@example.com") for e in events)
    assert await session.scalar(select(User.id)) is None
    assert await session.scalar(select(ActivityLog.id)) is None


@pytest.mark.asyncio
async def test_ip_limit_only_records_first_rejection_per_window(session, patch_redis):
    from fastapi import HTTPException
    from src.common.middleware.rate_limit import rate_limit
    from src.db_model import SecurityEvent

    for ip in ("192.0.2.9", "::ffff:192.0.2.9", "192.0.2.10"):
        with pytest.raises(HTTPException) as exc:
            await rate_limit("test", patch_redis, max_requests=0, ip=ip, session=session)
        assert exc.value.status_code == 429
    events = (await session.scalars(select(SecurityEvent))).all()
    assert len(events) == 2
    assert all((e.event_type, e.outcome, e.reason_code) ==
               ("rate_limit", "rejected", "REQUEST_TOO_FREQUENT") for e in events)


@pytest.mark.asyncio
async def test_detached_failure_logs_safe_fields_and_preserves_rejection(monkeypatch, caplog):
    from src.common import database
    from src.common.security_event import Operation

    def unavailable():
        raise RuntimeError("private database details")

    monkeypatch.setattr(database, "get_engine", unavailable)
    event = Operation("auth_login")
    with pytest.raises(ValidationError, match="INCORRECT_PASSWORD"):
        async with event.guard():
            raise ValidationError("INCORRECT_PASSWORD", details=400)
    failure, = [r for r in caplog.records if getattr(r, "event", "") == "security_event_write_failed"]
    assert failure.levelname == "ERROR" and failure.reason_code == "INCORRECT_PASSWORD"
    assert failure.event_type == "auth_login" and "private" not in caplog.text
