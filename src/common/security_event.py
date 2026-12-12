"""Append one result per operation. Never serialize requests or exception text."""

from __future__ import annotations

import logging
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from uuid import uuid4

from fastapi import HTTPException
from sqlalchemy.ext.asyncio import AsyncSession

from src.apps.submit.metadata import normalize_device_id
from src.common import crypto, database
from src.common.exceptions import AppException
from src.common.middleware.client_ip import client_ip_var, request_var
from src.db_model.security_event import EventType, Outcome, SecurityEvent, Source

logger = logging.getLogger(__name__)

# Only stable application codes can cross the audit boundary (no upstream messages).
_REASONS = {
    "INVALID_TOKEN", "VOTE_TOKEN_REQUIRED", "SUBMIT_LOCKED", "VOTE_WINDOW_CLOSED",
    "VOTE_SUBMISSIONS_PAUSED", "VOTE_WINDOW_INVALID", "NOMINATION_CLOSED",
    "NOMINATION_NOT_CONFIGURED", "INVALID_CONTENT", "INVALID_CANDIDATE",
    "QUESTIONNAIRE_NOT_COMPLETED", "EMPTY_PAPER_SUBMIT", "INVALID_PAPER_ANSWER",
    "QUESTIONNAIRE_CONFIGURATION_ERROR", "CAPTCHA_REQUIRED", "CAPTCHA_FAILED",
    "CAPTCHA_UNAVAILABLE", "REQUEST_TOO_FREQUENT", "INCORRECT_VERIFY_CODE",
    "INCORRECT_PASSWORD", "USER_REMOVED", "REREGISTER_COOLDOWN", "INVALID_PHONE",
    "INVALID_EMAIL", "USER_NOT_FOUND", "VOTE_CONTACT_LOCKED", "USER_ALREADY_EXIST",
    "SEND_COOLDOWN", "SEND_DAILY_LIMIT",
    "EMAIL_SEND_FAILED", "SMS_SEND_FAILED", "SMS_VERIFY_FAILED",
    "ALIYUN_NOT_CONFIGURED",
}


def _failure(exc: Exception) -> tuple[Outcome, str]:
    if (reason := getattr(exc, "reason_code", None)) in _REASONS:
        return "rejected", reason
    if isinstance(exc, AppException):
        code, status = exc.message, exc.details
    elif isinstance(exc, HTTPException):
        code, status = exc.detail, exc.status_code
    elif isinstance(exc, ValueError):
        return "rejected", "INVALID_CONTENT"
    else:
        return "failed", "INTERNAL_ERROR"
    known = isinstance(code, str) and code in _REASONS
    if isinstance(status, int) and status >= 500:
        return "failed", code if known else "INTERNAL_ERROR"
    if not known:
        code = "INVALID_TOKEN" if status == 401 else "INVALID_CONTENT"
    return "rejected", code


@dataclass
class Operation:
    event_type: EventType
    session: AsyncSession | None = None
    user_id: str | None = None
    vote_year: int | None = None
    provider: str | None = None
    contact_idx: bytes | None = None
    ip: str | None = None
    device_id: str | None = None
    client_env: dict[str, str] | None = None
    fill_duration_ms: int | None = None
    source: Source = "system"
    request_id: str | None = None
    id: str = field(default_factory=lambda: str(uuid4()))
    committed: bool = False

    def __post_init__(self) -> None:
        request = request_var.get()
        if request is not None:
            self.source = (
                "graphql" if request.url.path.rstrip("/") == "/graphql" else "rest"
            )
            self.request_id = getattr(request.state, "request_id", None)
        self.ip = crypto.normalize_ip(client_ip_var.get() or self.ip)
        device = normalize_device_id(self.device_id)
        self.device_id = device if device and len(device) <= 128 else None

    def record_in_tx(
        self, session: AsyncSession, outcome: Outcome = "accepted",
        *, reason_code: str | None = None, row_id: int | None = None,
        attempt: int | None = None,
    ) -> None:
        category = None
        if self.event_type.startswith("vote_"):
            category = self.event_type.removeprefix("vote_")
        elif self.event_type == "questionnaire_submit":
            category = "questionnaire"
        session.add(SecurityEvent(
            id=self.id, request_id=self.request_id, source=self.source,
            event_type=self.event_type, outcome=outcome, reason_code=reason_code,
            user_id=self.user_id, vote_year=self.vote_year, provider=self.provider,
            contact_idx=self.contact_idx, device_id=self.device_id,
            client_env=self.client_env, fill_duration_ms=self.fill_duration_ms,
            ip_enc=crypto.encrypt(
                self.ip, crypto.aad_for("security_event", "ip", self.id),
            ),
            ip_idx=crypto.ip_blind_index(self.ip), ip_prefix=crypto.ip_prefix(self.ip),
            business_category=category, business_row_id=row_id,
            business_attempt=attempt,
        ))

    async def record_detached(
        self, outcome: Outcome, reason_code: str | None = None
    ) -> None:
        try:
            bind = (
                self.session.bind if self.session is not None else database.get_engine()
            )
            async with AsyncSession(bind) as session:
                self.record_in_tx(session, outcome, reason_code=reason_code)
                await session.commit()
                self.committed = True
        except Exception as exc:
            logger.error(
                "security_event_write_failed event_type=%s outcome=%s "
                "reason_code=%s request_id=%s",
                self.event_type,
                outcome,
                reason_code,
                self.request_id,
                extra={
                    "event": "security_event_write_failed",
                    "event_id": self.id,
                    "event_type": self.event_type,
                    "outcome": outcome,
                    "reason_code": reason_code,
                    "request_id": self.request_id,
                    "error_type": type(exc).__name__,
                },
            )

    @asynccontextmanager
    async def guard(self) -> AsyncIterator[None]:
        """Roll back before opening a separate short transaction for a refusal."""
        try:
            yield
        except Exception as exc:
            if not self.committed:
                if self.session is not None:
                    try:
                        await self.session.rollback()
                    except Exception as rollback_error:
                        logger.error(
                            "security_event_rollback_failed event_id=%s error_type=%s",
                            self.id,
                            type(rollback_error).__name__,
                        )
                await self.record_detached(*_failure(exc))
            raise
