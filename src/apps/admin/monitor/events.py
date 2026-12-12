"""Read-side queries for account evidence, separate from the four raw ballots."""

from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy import case, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.sql.selectable import CTE

from src.apps.admin.monitor.scoring import REJECTION_WINDOW_MINUTES
from src.db_model.questionnaire_def import PaperAnswer
from src.db_model.security_event import SecurityEvent as Event
from src.db_model.user import User

_SCRIPTED_UA_MARKERS = ("headless", "phantom", "selenium", "python-requests",
                        "curl", "wget", "httpx", "bot")
_PAPER = Event.event_type == "questionnaire_submit"
_VOTE = Event.event_type.in_(("vote_character", "vote_music", "vote_cp", "vote_dojin"))
_SUCCESS = Event.outcome.in_(("accepted", "idempotent_noop"))


def ua_flags(env: Any, sqlite: bool) -> tuple[Any, Any]:
    """Only an actual, nonempty UA string counts as a browser environment."""
    is_text = (func.json_type(env, "$.ua") == "text" if sqlite
               else func.json_typeof(env["ua"]) == "string")
    ua = case((is_text, env["ua"].as_string()), else_="")
    scripted = or_(
        *(func.lower(ua).contains(marker) for marker in _SCRIPTED_UA_MARKERS)
    )
    return ua != "", scripted


def event_features(year: int, sqlite: bool) -> CTE:
    has_ua, scripted = ua_flags(Event.client_env, sqlite)
    cutoff = datetime.now(UTC) - timedelta(minutes=REJECTION_WINDOW_MINUTES)
    paper = _PAPER & _SUCCESS
    recent_rejection = (Event.outcome == "rejected") & (Event.occurred_at >= cutoff)
    # Never join answers here: one questionnaire operation may have many answer rows.
    return select(
        Event.user_id.label("vote_id"),
        func.min(Event.fill_duration_ms).filter(
            _PAPER, Event.outcome == "accepted",
        ).label("paper_fill"),
        func.max(case((has_ua, 1), else_=0)).filter(paper).label("paper_env"),
        func.max(case((scripted, 1), else_=0)).filter(paper).label("paper_scripted"),
        func.count().filter(recent_rejection).label("recent_rejections"),
    ).where(
        Event.vote_year == year, Event.user_id.is_not(None), paper | recent_rejection,
    ).group_by(Event.user_id).cte("monitor_events")


async def questionnaire_overview(session: AsyncSession, year: int) -> dict[str, Any]:
    participants = await session.scalar(select(
        func.count(func.distinct(PaperAnswer.vote_id))
    ).where(PaperAnswer.vote_year == year))
    rows = await session.execute(select(Event.outcome, func.count()).where(
        Event.vote_year == year, _PAPER,
    ).group_by(Event.outcome))
    counts = {outcome: count for outcome, count in rows}
    return {"questionnaire_participants": participants, "questionnaire_events": counts}


async def account_activity(
    session: AsyncSession, year: int, vote_id: str, page: int, page_size: int,
) -> dict[str, Any]:
    registration = (await session.execute(select(
        User.register_date, User.register_ip_idx, User.register_ip_prefix,
        User.register_device_id,
    ).where(User.id == vote_id))).one_or_none()
    index = registration.register_ip_idx if registration else None
    prefix = registration.register_ip_prefix if registration else None
    scope = (
        Event.user_id == vote_id,
        or_(Event.vote_year == year, Event.vote_year.is_(None)),
    )

    def any_match(kind: Any):
        # NULL means there was no comparable pair, not a mismatch.
        return func.max(case((Event.ip_idx == index, 1), else_=0)).filter(
            Event.vote_year == year, kind, _SUCCESS, Event.ip_idx.is_not(None),
        )

    totals = (await session.execute(select(
        func.count().label("event_total"),
        func.count().filter(Event.outcome == "rejected").label("rejected_count"),
        func.count().filter(Event.outcome == "failed").label("failed_count"),
        any_match(_VOTE).label("vote_match"),
        any_match(_PAPER).label("paper_match"),
    ).where(*scope))).one()
    has_ua, scripted = ua_flags(
        Event.client_env, session.get_bind().dialect.name == "sqlite"
    )
    relation = case(
        ((Event.ip_idx == index) & Event.ip_idx.is_not(None), "same_ip"),
        ((Event.ip_prefix == prefix) & Event.ip_prefix.is_not(None), "same_prefix"),
        (Event.ip_prefix.is_not(None) & (prefix is not None), "different_prefix"),
        else_="unknown",
    )
    timeline = await session.execute(
        select(
            Event.id,
            Event.occurred_at,
            Event.vote_year,
            Event.source,
            Event.event_type,
            Event.outcome,
            Event.reason_code,
            Event.provider,
            Event.ip_prefix,
            Event.device_id,
            Event.fill_duration_ms,
            Event.business_category,
            Event.business_attempt,
            relation.label("ip_relation"),
            case((scripted, "scripted"), (has_ua, "present"), else_="missing").label(
                "ua_kind"
            ),
        )
        .where(*scope)
        .order_by(Event.occurred_at.desc(), Event.id.desc())
        .offset((page - 1) * page_size)
        .limit(page_size)
    )
    batches = (await session.execute(select(
        PaperAnswer.attempt, func.min(PaperAnswer.created_at).label("created_at"),
        func.count().label("answer_count"),
        func.count().filter(PaperAnswer.invalidated).label("invalidated_count"),
        func.count().over().label("batch_total"),
    ).where(PaperAnswer.vote_id == vote_id, PaperAnswer.vote_year == year)
        .group_by(PaperAnswer.attempt)
        .order_by(PaperAnswer.attempt.desc().nulls_last()).limit(20))).all()
    return {
        "register_date": registration.register_date if registration else None,
        "register_ip_prefix": prefix,
        "register_device_id": (
            (registration.register_device_id or None) if registration else None
        ),
        "register_to_vote_ip_match": totals.vote_match if index else None,
        "register_to_questionnaire_ip_match": totals.paper_match if index else None,
        "event_total": totals.event_total,
        "event_page": page,
        "event_page_size": page_size,
        "rejected_count": totals.rejected_count,
        "failed_count": totals.failed_count,
        "security_events": timeline.mappings().all(),
        "questionnaire_batch_total": batches[0].batch_total if batches else 0,
        "questionnaire_batches": [
            {
                "attempt": row.attempt,
                "created_at": row.created_at,
                "answer_count": row.answer_count,
                "invalidated": bool(row.invalidated_count),
            }
            for row in batches
        ],
    }
