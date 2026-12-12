"""Atomic send admission and daily channel volume monitoring."""

from __future__ import annotations

import logging
import math
from datetime import datetime, time, timedelta
from typing import Literal
from zoneinfo import ZoneInfo

from redis.asyncio import Redis

from src.common.config import get_settings
from src.common.crypto import blind_index
from src.common.exceptions import RateLimitError

logger = logging.getLogger(__name__)

Channel = Literal["email", "sms"]
SEND_COOLDOWN_SECONDS = 120
_BUSINESS_TZ = ZoneInfo("Asia/Shanghai")

# The email script appends its code-state updates to this admission script,
# so the cooldown, quotas and code renewal remain one atomic operation.
SEND_ADMISSION_SCRIPT = """
if redis.call('EXISTS', KEYS[1]) == 1 then
    return {0, 0}
end
if tonumber(redis.call('GET', KEYS[2]) or '0') >= tonumber(ARGV[2]) then
    return {-1, 0}
end
redis.call('SET', KEYS[1], 'guard', 'EX', ARGV[1])
redis.call('INCR', KEYS[2])
redis.call('EXPIRE', KEYS[2], ARGV[3])
local total = redis.call('INCR', KEYS[3])
redis.call('EXPIRE', KEYS[3], ARGV[3])
local alert = 0
if tonumber(ARGV[4]) > 0 and total >= tonumber(ARGV[4]) then
    if redis.call('SET', KEYS[4], '1', 'EX', ARGV[3], 'NX') then
        alert = 1
    end
end
"""
SEND_RESULT_SCRIPT = "return {total, alert}"


class SendBudgetExceeded(RateLimitError):
    """Distinguish the two admission decisions without changing the public error."""

    def __init__(self, reason_code: str) -> None:
        super().__init__("REQUEST_TOO_FREQUENT", details=429)
        self.reason_code = reason_code


def _daily_window(now: datetime) -> tuple[str, int]:
    local = now.astimezone(_BUSINESS_TZ)
    midnight = datetime.combine(
        local.date() + timedelta(days=1), time.min, _BUSINESS_TZ
    )
    return local.date().isoformat(), max(
        1, math.ceil((midnight - local).total_seconds())
    )


async def reserve_send(
    redis: Redis,
    channel: Channel,
    contact: str,
    *,
    guard_key: str | None = None,
    state_script: str = "",
    state_keys: tuple[str, ...] = (),
    state_args: tuple[str | int, ...] = (),
) -> None:
    """Reserve one sending attempt after CAPTCHA, before contacting the provider."""
    index = blind_index("phone" if channel == "sms" else "email", contact)
    assert index is not None
    contact_id = index.hex()
    day, ttl = _daily_window(datetime.now(_BUSINESS_TZ))
    prefix = f"sendcode-budget:{channel}:{day}"
    settings = get_settings()
    threshold = (
        settings.sms_daily_send_warning_threshold
        if channel == "sms"
        else settings.email_daily_send_warning_threshold
    )
    total, alert = await redis.eval(
        SEND_ADMISSION_SCRIPT + state_script + "\n" + SEND_RESULT_SCRIPT,
        4 + len(state_keys),
        guard_key or f"sendcode-guard:{channel}:{contact_id}",
        f"{prefix}:contact:{contact_id}",
        f"{prefix}:total",
        f"{prefix}:alert",
        *state_keys,
        SEND_COOLDOWN_SECONDS,
        settings.send_code_daily_contact_limit,
        ttl,
        threshold,
        *state_args,
    )
    if total <= 0:
        reason = "SEND_COOLDOWN" if total == 0 else "SEND_DAILY_LIMIT"
        raise SendBudgetExceeded(reason)
    if alert:
        logger.warning(
            "verification_send_daily_threshold channel=%s day=%s count=%d threshold=%d",
            channel, day, total, threshold,
            extra={
                "event": "verification_send_daily_threshold",
                "channel": channel,
                "day": day,
                "count": total,
                "threshold": threshold,
            },
        )
