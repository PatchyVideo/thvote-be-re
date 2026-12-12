"""Share a single audit boundary across the HTTP entry point and domain service."""

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from contextvars import ContextVar

from sqlalchemy.ext.asyncio import AsyncSession

from src.apps.submit.metadata import build_client_env
from src.apps.submit.schemas import SubmitMetadata
from src.common.security_event import Operation
from src.db_model.security_event import EventType

_current: ContextVar[Operation | None] = ContextVar("submission", default=None)


@asynccontextmanager
async def submission(
    event_type: EventType, session: AsyncSession, meta: SubmitMetadata,
    vote_year: int, *, user_id: str | None = None,
) -> AsyncIterator[Operation]:
    # Services may also be called directly without an HTTP entry point.
    if existing := _current.get():
        yield existing
        return
    # Direct service calls have no trusted HTTP User-Agent.
    env = (
        build_client_env(meta.client_env, None)
        if user_id is not None
        else meta.client_env
    )
    event = Operation(
        event_type, session, user_id=user_id, vote_year=vote_year, ip=meta.user_ip,
        device_id=meta.additional_fingreprint, fill_duration_ms=meta.fill_duration_ms,
        client_env=env,
    )
    token = _current.set(event)
    try:
        async with event.guard():
            yield event
    finally:
        _current.reset(token)


async def commit_submission(
    session: AsyncSession,
    *,
    changed: bool,
    attempt: int | None,
    row_id: int | None = None,
) -> None:
    event = _current.get()
    if event:
        event.record_in_tx(
            session, "accepted" if changed else "idempotent_noop",
            attempt=attempt, row_id=row_id,
        )
    await session.commit()
    if event:
        event.committed = True
