"""Transaction boundary shared by all administrative disposition writers."""

from dataclasses import dataclass
from typing import Any

from sqlalchemy import func, select, union
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.ext.asyncio import AsyncSession

from src.apps.result.eligibility import lock_publication_year
from src.common.middleware.client_ip import request_var
from src.db_model import (
    AdminAuditLog,
    DojinNomination,
    FinalRanking,
    PaperAnswer,
    RawCharacterSubmit,
    RawCPSubmit,
    RawDojinSubmit,
    RawMusicSubmit,
    RawPaperSubmit,
    ResultDispositionRevision,
)


@dataclass(frozen=True)
class AdminPrincipal:
    actor_kind: str
    actor_id: str


SHARED_ADMIN = AdminPrincipal("shared", "legacy-admin")


async def affected_years(session: AsyncSession, user_id: str, current: int) -> set[int]:
    """Include the current year and unarchived participation."""
    years = union(*(
        select(model.vote_year.label("year")).where(model.vote_id == user_id)
        for model in (RawCharacterSubmit, RawMusicSubmit, RawCPSubmit, RawDojinSubmit,
                      RawPaperSubmit, PaperAnswer, DojinNomination)
    )).subquery()
    stmt = select(years.c.year).where(
        years.c.year.is_not(None), years.c.year.not_in(select(FinalRanking.vote_year)),
    )
    return {current, *await session.scalars(stmt)}


async def commit_disposition(
    session: AsyncSession, actor: AdminPrincipal, *, action: str, year: int | None,
    target_type: str, target_id: str, before: dict[str, Any] | None,
    after: dict[str, Any], revisions: set[int], reason_code: str | None = None,
    note: str | None = None,
) -> None:
    """Append even repeat actions, but advance only years whose state changed."""
    request = request_var.get()
    session.add(AdminAuditLog(
        actor_kind=actor.actor_kind, actor_id=actor.actor_id, action=action,
        request_id=getattr(request.state, "request_id", None) if request else None,
        vote_year=year, target_type=target_type, target_id=target_id,
        before_state=before, after_state=after, reason_code=reason_code, note=note,
    ))
    table = ResultDispositionRevision
    insert = sqlite_insert if session.get_bind().dialect.name == "sqlite" else pg_insert
    try:
        # Ordered, atomic upserts serialize concurrent changes including the first one.
        for vote_year in sorted(revisions):
            await lock_publication_year(session, vote_year)
            stmt = insert(table).values(vote_year=vote_year, revision=1)
            await session.execute(stmt.on_conflict_do_update(
                index_elements=[table.vote_year],
                set_={"revision": table.revision + 1, "updated_at": func.now()},
            ))
        await session.commit()
    except Exception:
        await session.rollback()
        raise


async def set_exclusion(
    session: AsyncSession,
    actor: AdminPrincipal,
    year: int,
    user_id: str,
    excluded: bool,
    reason_code: str | None,
    note: str | None,
) -> bool:
    from datetime import UTC, datetime

    from src.db_model import User, VoterExclusion

    # Lock the parent even on the first exclusion when there is no state row yet.
    if (
        await session.scalar(
            select(User.id).where(User.id == user_id).with_for_update()
        )
        is None
    ):
        return False
    row = await session.get(VoterExclusion, (year, user_id), populate_existing=True)
    before = None
    if row:
        before = {
            "excluded": row.excluded,
            "reason_code": row.reason_code,
            "note": row.note,
        }
    else:
        row = VoterExclusion(vote_year=year, user_id=user_id, excluded=False)
        session.add(row)
    changed = row.excluded != excluded
    row.excluded = excluded
    row.reason_code = reason_code
    row.note = note
    row.updated_at = datetime.now(UTC)
    row.actor_id = actor.actor_id
    await commit_disposition(
        session, actor, action="exclude" if excluded else "restore", year=year,
        target_type="voter_exclusion", target_id=user_id, before=before,
        after={"excluded": excluded, "reason_code": reason_code, "note": note},
        revisions={year} if changed else set(), reason_code=reason_code, note=note,
    )
    return True


async def audit_page(
    session: AsyncSession,
    *,
    page: int,
    page_size: int,
    vote_year: int | None = None,
    target_type: str | None = None,
    target_id: str | None = None,
    action: str | None = None,
    user_id: str | None = None,
) -> tuple[list[AdminAuditLog], int]:
    log = AdminAuditLog
    filters = []
    if vote_year is not None:
        filters.append(log.vote_year == vote_year)
    if target_type is not None:
        filters.append(log.target_type == target_type)
    if target_id is not None:
        filters.append(log.target_id == target_id)
    if action is not None:
        filters.append(log.action == action)
    if user_id is not None:
        filters.append(
            (
                log.target_type.in_(
                    ("user", "voter_exclusion", "voter_review", "paper_answer")
                )
                & (log.target_id == user_id)
            )
            | (log.after_state["user_id"].as_string() == user_id)
        )
    total = await session.scalar(select(func.count()).select_from(log).where(*filters))
    rows = await session.scalars(select(log).where(*filters)
                                 .order_by(log.occurred_at.desc(), log.id.desc())
                                 .offset((page - 1) * page_size).limit(page_size))
    return list(rows), total or 0
