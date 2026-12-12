"""Statistical eligibility only. Never use this filter for login or submission."""

from sqlalchemy import CompoundSelect, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from src.db_model import ResultDispositionRevision, User, VoterExclusion


def excluded_user_ids(year: int) -> CompoundSelect:
    return select(User.id).where(User.removed.is_(True)).union_all(
        select(VoterExclusion.user_id).where(
            VoterExclusion.vote_year == year, VoterExclusion.excluded.is_(True),
        )
    )


async def current_revision(session: AsyncSession, year: int) -> int:
    table = ResultDispositionRevision
    return (
        await session.scalar(select(table.revision).where(table.vote_year == year)) or 0
    )


async def lock_publication_year(session: AsyncSession, year: int) -> None:
    """Serialize publication with dispositions, even at revision zero."""
    if session.get_bind().dialect.name == "postgresql":
        await session.execute(select(func.pg_advisory_xact_lock(0x544856, year)))
