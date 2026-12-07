"""Email verification code service.

Mirrors Rust user-manager behavior:
    code key:     email-verify-{email}           TTL 3600s
    guard key:    email-verify-guard-{email}     TTL 120s
    attempts key: email-verify-attempts-{email}  expires with code
    issue key:    email-code-issue-{email}     TTL 3600s

The guard prevents resends within 120s; the code itself lives for 1 hour
to give users time to switch tabs / open mail clients.

The attempts counter is a Python-side addition (Rust had none): a 6-digit
code that lives an hour and is only guarded by a per-IP login limit can be
brute-forced from many IPs.  After MAX_WRONG_ATTEMPTS mismatches the code is
invalidated and the user must request a new one.

Codes are 6 random digits with leading zeros preserved.
"""

from __future__ import annotations

import logging
import secrets
from dataclasses import dataclass
from functools import lru_cache

from src.common.aliyun.dm_smtp_client import AliyunDmSmtpClient, get_dm_smtp_client
from src.common.exceptions import ValidationError
from src.common.redis import get_redis
from src.common.verification.send_budget import SEND_COOLDOWN_SECONDS, reserve_send

logger = logging.getLogger(__name__)

CODE_TTL_SECONDS = 3600
GUARD_TTL_SECONDS = SEND_COOLDOWN_SECONDS
CODE_LENGTH = 6
MAX_WRONG_ATTEMPTS = 5


def _code_key(email: str) -> str:
    return f"email-verify-{email}"


def _guard_key(email: str) -> str:
    return f"email-verify-guard-{email}"


def _attempts_key(email: str) -> str:
    return f"email-verify-attempts-{email}"


def _issue_key(email: str) -> str:
    return f"email-code-issue-{email}"


# All code state changes are atomic, including renewal and failure cleanup.
_SEND_SCRIPT = """
redis.call('SET', KEYS[5], ARGV[5], 'EX', ARGV[6])
redis.call('SET', KEYS[7], ARGV[7], 'EX', ARGV[6])
redis.call('DEL', KEYS[6])
"""

_ROLLBACK_SCRIPT = """
if redis.call('GET', KEYS[3]) == ARGV[1] then
    return redis.call('DEL', KEYS[1], KEYS[2], KEYS[3])
end
return 0
"""

_CONSUME_SCRIPT = """
local expected = redis.call('GET', KEYS[1])
if not expected then
    redis.call('DEL', KEYS[2], KEYS[3])
    return 0
end
local attempts = tonumber(redis.call('GET', KEYS[2]) or '0')
if not attempts or attempts < 0 or attempts >= tonumber(ARGV[2]) then
    redis.call('DEL', KEYS[1], KEYS[2], KEYS[3])
    return -1
end
if expected == ARGV[1] then
    redis.call('DEL', KEYS[1], KEYS[2], KEYS[3])
    return 1
end
attempts = redis.call('INCR', KEYS[2])
if attempts >= tonumber(ARGV[2]) then
    redis.call('DEL', KEYS[1], KEYS[2], KEYS[3])
    return -1
end
local remaining = redis.call('PTTL', KEYS[1])
if remaining >= 0 then
    redis.call('PEXPIRE', KEYS[2], remaining)
elseif attempts == 1 then
    redis.call('EXPIRE', KEYS[2], ARGV[3])
end
return 0
"""


def _generate_code() -> str:
    """Return a 6-digit numeric code with leading zeros preserved."""
    return f"{secrets.randbelow(10 ** CODE_LENGTH):0{CODE_LENGTH}d}"


@dataclass
class EmailCodeService:
    """Generate / send / consume email verification codes via Redis + Aliyun DM."""

    smtp_client: AliyunDmSmtpClient

    async def send(self, email: str) -> None:
        """Generate a code, persist to Redis, and dispatch via SMTP.

        Raises:
            RateLimitError("REQUEST_TOO_FREQUENT") if cooldown or daily quota
                blocks sending.
            ExternalAPIError("EMAIL_SEND_FAILED") if SMTP delivery fails;
                in that case the freshly written code is removed from
                Redis to avoid ghost codes.

        Concurrency: the guard and daily quota are reserved atomically, so two
        concurrent sends to the same address resolve to one winner; the
        loser raises ``REQUEST_TOO_FREQUENT``.
        Without this, a fast double-tap would generate two codes, send
        two emails (paying twice) and the second code would silently
        overwrite the first in Redis.
        """
        redis = await get_redis()
        code = _generate_code()
        issue_id = secrets.token_hex(16)
        await reserve_send(
            redis,
            "email",
            email,
            guard_key=_guard_key(email),
            state_script=_SEND_SCRIPT,
            state_keys=(_code_key(email), _attempts_key(email), _issue_key(email)),
            state_args=(code, CODE_TTL_SECONDS, issue_id),
        )

        try:
            await self.smtp_client.send_verification_email(recipient=email, code=code)
        except Exception:
            # SMTP failed -- drop the code so the user is not locked out
            # with a phantom "valid" code they can never see.  Keep the
            # guard alive: anti-spam still wanted, and the failure may
            # be transient (next attempt after 120s succeeds).
            try:
                # Only remove this send's state, even if a newer code has
                # already been issued after the resend guard expired.
                await redis.eval(
                    _ROLLBACK_SCRIPT,
                    3,
                    _code_key(email),
                    _attempts_key(email),
                    _issue_key(email),
                    issue_id,
                )
            except Exception:
                logger.exception("failed to roll back email code key after SMTP error")
            raise

    async def consume(self, email: str, submitted_code: str) -> None:
        """Validate and consume a previously sent code.

        Successful validation deletes the code (one-shot).  Mismatch /
        absence raises ValidationError("INCORRECT_VERIFY_CODE").  The
        MAX_WRONG_ATTEMPTS-th mismatch also invalidates the code, so a
        later correct guess fails too; the error code stays the same so
        the client contract is unchanged.
        """
        redis = await get_redis()
        result = await redis.eval(
            _CONSUME_SCRIPT,
            3,
            _code_key(email),
            _attempts_key(email),
            _issue_key(email),
            submitted_code,
            MAX_WRONG_ATTEMPTS,
            CODE_TTL_SECONDS,
        )
        if result == -1:
            logger.warning(
                "email code invalidated after %d wrong attempts", MAX_WRONG_ATTEMPTS
            )
        if result != 1:
            raise ValidationError("INCORRECT_VERIFY_CODE", details=400)


@lru_cache(maxsize=1)
def get_email_code_service() -> EmailCodeService:
    """Return the process-wide EmailCodeService singleton."""
    return EmailCodeService(smtp_client=get_dm_smtp_client())
