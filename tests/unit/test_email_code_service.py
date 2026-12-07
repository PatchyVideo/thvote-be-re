"""EmailCodeService unit tests with an in-memory fake Redis."""

from __future__ import annotations

import fakeredis.aioredis
import pytest

from src.common.exceptions import RateLimitError, ValidationError
from src.common.verification.email_code import (
    CODE_TTL_SECONDS,
    GUARD_TTL_SECONDS,
    MAX_WRONG_ATTEMPTS,
    EmailCodeService,
)


class _FakeSmtp:
    def __init__(self):
        self.calls: list[tuple[str, str]] = []
        self.fail = False

    async def send_verification_email(self, *, recipient: str, code: str) -> None:
        if self.fail:
            raise RuntimeError("smtp boom")
        self.calls.append((recipient, code))


@pytest.fixture
def fake_redis(monkeypatch):
    fake = fakeredis.aioredis.FakeRedis(decode_responses=True)

    async def _get_redis_stub():
        return fake

    monkeypatch.setattr("src.common.verification.email_code.get_redis", _get_redis_stub)
    return fake


@pytest.mark.asyncio
async def test_send_writes_code_and_guard(fake_redis):
    smtp = _FakeSmtp()
    svc = EmailCodeService(smtp_client=smtp)

    await svc.send("a@example.com")

    code_value = await fake_redis.get("email-verify-a@example.com")
    code_ttl = await fake_redis.ttl("email-verify-a@example.com")
    guard_value = await fake_redis.get("email-verify-guard-a@example.com")
    guard_ttl = await fake_redis.ttl("email-verify-guard-a@example.com")
    assert len(code_value) == 6 and code_value.isdigit()
    assert code_ttl == CODE_TTL_SECONDS
    assert guard_value == "guard"
    assert guard_ttl == GUARD_TTL_SECONDS
    assert smtp.calls == [("a@example.com", code_value)]
    assert await fake_redis.exists("email-code-issue-a@example.com")
    assert await fake_redis.ttl("email-code-issue-a@example.com") == CODE_TTL_SECONDS
    await svc.consume("a@example.com", code_value)
    assert not await fake_redis.exists("email-code-issue-a@example.com")
    assert await fake_redis.exists("email-verify-guard-a@example.com")


@pytest.mark.asyncio
async def test_send_rate_limited_when_guard_present(fake_redis):
    await fake_redis.set("email-verify-guard-a@example.com", "guard", ex=120)
    svc = EmailCodeService(smtp_client=_FakeSmtp())

    with pytest.raises(RateLimitError):
        await svc.send("a@example.com")


@pytest.mark.asyncio
async def test_send_rolls_back_code_on_smtp_failure(fake_redis):
    smtp = _FakeSmtp()
    smtp.fail = True
    svc = EmailCodeService(smtp_client=smtp)

    with pytest.raises(RuntimeError):
        await svc.send("a@example.com")

    # code should be removed; guard remains (anti-spam still wanted)
    assert not await fake_redis.exists("email-verify-a@example.com")
    assert not await fake_redis.exists("email-verify-attempts-a@example.com")
    assert not await fake_redis.exists("email-code-issue-a@example.com")
    assert await fake_redis.exists("email-verify-guard-a@example.com")


@pytest.mark.asyncio
async def test_consume_one_shot(fake_redis):
    await fake_redis.set("email-verify-a@example.com", "123456", ex=3600)
    svc = EmailCodeService(smtp_client=_FakeSmtp())

    await svc.consume("a@example.com", "123456")
    assert not await fake_redis.exists("email-verify-a@example.com")

    # Re-using the same code now fails
    with pytest.raises(ValidationError):
        await svc.consume("a@example.com", "123456")


@pytest.mark.asyncio
async def test_consume_wrong_code(fake_redis):
    await fake_redis.set("email-verify-a@example.com", "000000", ex=3600)
    svc = EmailCodeService(smtp_client=_FakeSmtp())

    with pytest.raises(ValidationError):
        await svc.consume("a@example.com", "000001")


@pytest.mark.asyncio
async def test_consume_unknown_email(fake_redis):
    svc = EmailCodeService(smtp_client=_FakeSmtp())
    with pytest.raises(ValidationError):
        await svc.consume("nobody@example.com", "000000")


@pytest.mark.asyncio
async def test_consume_invalidates_code_after_max_wrong_attempts(fake_redis):
    """A brute-forcer gets MAX_WRONG_ATTEMPTS guesses, then the code is dead
    even if the next guess is right."""
    await fake_redis.set("email-verify-a@example.com", "123456", ex=3600)
    svc = EmailCodeService(smtp_client=_FakeSmtp())

    for _ in range(MAX_WRONG_ATTEMPTS):
        with pytest.raises(ValidationError):
            await svc.consume("a@example.com", "000000")

    assert not await fake_redis.exists("email-verify-a@example.com")
    with pytest.raises(ValidationError):
        await svc.consume("a@example.com", "123456")


@pytest.mark.asyncio
async def test_consume_succeeds_below_attempt_limit(fake_redis):
    """Control: one fewer wrong guess must NOT kill the code."""
    await fake_redis.set("email-verify-a@example.com", "123456", ex=3600)
    svc = EmailCodeService(smtp_client=_FakeSmtp())

    for _ in range(MAX_WRONG_ATTEMPTS - 1):
        with pytest.raises(ValidationError):
            await svc.consume("a@example.com", "000000")

    await svc.consume("a@example.com", "123456")
    assert not await fake_redis.exists("email-verify-a@example.com")
    assert not await fake_redis.exists("email-verify-attempts-a@example.com")


@pytest.mark.asyncio
async def test_send_resets_wrong_attempt_counter(fake_redis):
    """A fresh code starts with a fresh budget of guesses."""
    await fake_redis.set("email-verify-attempts-a@example.com", "4", ex=3600)
    svc = EmailCodeService(smtp_client=_FakeSmtp())

    await svc.send("a@example.com")
    assert not await fake_redis.exists("email-verify-attempts-a@example.com")


@pytest.mark.asyncio
async def test_attempts_expire_with_code(fake_redis):
    await fake_redis.set("email-verify-a@example.com", "123456", ex=60)
    svc = EmailCodeService(smtp_client=_FakeSmtp())

    with pytest.raises(ValidationError):
        await svc.consume("a@example.com", "000000")

    code_ttl = await fake_redis.pttl("email-verify-a@example.com")
    attempts_ttl = await fake_redis.pttl("email-verify-attempts-a@example.com")
    assert 0 < attempts_ttl <= code_ttl + 250
    assert code_ttl - attempts_ttl <= 250
