"""Shared per-account submission lock across REST and GraphQL."""

from contextlib import asynccontextmanager
from typing import AsyncIterator

from fastapi import HTTPException
from redis.asyncio import Redis

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from src.common.exceptions import UnauthorizedError
from src.db_model.user import User
from src.common.redis import acquire_lock, release_lock


@asynccontextmanager
async def submission_lock(user_id: str, redis: Redis) -> AsyncIterator[None]:
    key = f"lock-submit-{user_id}"
    token = await acquire_lock(key, conn=redis)
    if token is None:
        raise HTTPException(status_code=429, detail="SUBMIT_LOCKED")
    try:
        yield
    finally:
        await release_lock(key, token, conn=redis)


async def lock_active_voter(session: AsyncSession, vote_id: str) -> None:
    """Serialize account writes until commit/rollback, including the first ballot."""
    user_id = await session.scalar(
        select(User.id).where(User.id == vote_id, User.removed.is_(False))
        .with_for_update()
    )
    if user_id is None:
        raise UnauthorizedError("INVALID_TOKEN", details=401)
