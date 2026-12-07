"""Voting-period rules shared by authentication and submission endpoints."""

from datetime import UTC, datetime

from src.common.config import Settings, get_settings
from src.common.exceptions import VoteWindowError
from src.common.security.jwt import JWTValidationError, VoteTokenPayload


def vote_window(settings: Settings) -> tuple[datetime, datetime]:
    try:
        start = datetime.fromisoformat(settings.vote_start_iso)
        end = datetime.fromisoformat(settings.vote_end_iso)
        if start.tzinfo is None or end.tzinfo is None or start >= end:
            raise ValueError("invalid voting window")
    except ValueError as exc:
        raise VoteWindowError("VOTE_WINDOW_INVALID", details=503) from exc
    return start, end


def ensure_contact_changes_allowed() -> None:
    start, end = vote_window(get_settings())
    if start <= datetime.now(UTC) < end:
        raise VoteWindowError("VOTE_CONTACT_LOCKED", details=403)


def ensure_vote_token_allowed(payload: VoteTokenPayload, *, writing: bool) -> None:
    settings = get_settings()
    if payload.vote_year != settings.vote_year:
        raise JWTValidationError("INVALID_TOKEN")
    if not writing:
        return
    if settings.vote_submissions_paused:
        raise VoteWindowError("VOTE_SUBMISSIONS_PAUSED", details=403)
    start, end = vote_window(settings)
    if not start <= datetime.now(UTC) < end:
        raise VoteWindowError("VOTE_WINDOW_CLOSED", details=403)
