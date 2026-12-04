#!/usr/bin/env python3
"""Conservative offline reconciliation of legacy dojin nominations.

Dry-run by default. Supply the operator-verified, nonoverlapping nomination
window for the edition, never infer the edition from a calendar year.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.orm import load_only

_project_root = Path(__file__).resolve().parent.parent
if str(_project_root) not in sys.path:
    sys.path.insert(0, str(_project_root))

from src.common.config import get_settings  # noqa: E402
from src.common.database import normalize_async_database_url  # noqa: E402
from src.db_model import DojinNomination, RawDojinSubmit, User  # noqa: E402

_CONTENT_FIELDS = ("url", "title", "author", "dojin_type", "image_url", "reason")


def _utc(value: datetime) -> datetime:
    # PostgreSQL returns timezone-aware timestamps; SQLite tests store naive UTC.
    return value.replace(tzinfo=timezone.utc) if value.tzinfo is None else value.astimezone(timezone.utc)


def _timestamp(value: str) -> datetime:
    try:
        result = datetime.fromisoformat(value)
        if result.utcoffset() is None:
            raise ValueError
    except ValueError as exc:
        raise argparse.ArgumentTypeError("timestamp must include a UTC offset") from exc
    return _utc(result)


def _content(item: Any) -> tuple | None:
    if not isinstance(item, dict) or not all(field in item for field in _CONTENT_FIELDS):
        return None
    values = tuple(item[field] for field in _CONTENT_FIELDS)
    if not all(isinstance(value, str) for value in values[:4]):
        return None
    if not all(value is None or isinstance(value, str) for value in values[4:]):
        return None
    if not all(value.strip() for value in values[:4]):
        return None
    return values


def _batch_issue(
    raws: list[RawDojinSubmit],
    nominations: list[DojinNomination],
    year: int,
    start: datetime,
    end: datetime,
) -> str | None:
    if any(n.vote_year == year for n in nominations) or any(r.vote_year == year for r in raws):
        return "edition_already_recorded"
    if not raws:
        return "missing_raw"
    raw = raws[0]
    if raw.invalidated:
        return "latest_raw_invalidated"
    if raw.vote_year is not None or not start <= _utc(raw.created_at) < end:
        return "latest_raw_outside_legacy_window"
    # A tied or inconsistent chronology cannot identify the last submission.
    if any(
        _utc(previous.created_at) >= _utc(raw.created_at)
        or (raw.attempt is not None and raw.attempt == previous.attempt)
        for previous in raws[1:]
    ):
        return "ambiguous_raw_order"
    if not isinstance(raw.payload, list) or not 1 <= len(raw.payload) <= 5:
        return "invalid_payload_size"
    return None


def _source_is_proven(
    content: tuple,
    nomination: DojinNomination,
    raws: list[RawDojinSubmit],
    start: datetime,
    end: datetime,
) -> bool:
    """Link a review to its original raw and later unchanged re-submissions."""
    created = _utc(nomination.created_at)
    if not start <= created < end:
        return False

    occurrences: list[RawDojinSubmit] = []
    for raw in sorted(raws, key=lambda row: _utc(row.created_at)):
        if not isinstance(raw.payload, list):
            # A corrupt archival batch in the alleged source interval
            # cannot rule out another source for this review.
            if start <= _utc(raw.created_at) <= created:
                return False
            continue
        if raw is not raws[0] and start <= _utc(raw.created_at) <= created:
            if any(not isinstance(item, dict) or not isinstance(item.get("url"), str)
                   for item in raw.payload):
                return False
        same_url = [
            item for item in raw.payload
            if isinstance(item, dict) and item.get("url") == content[0]
        ]
        if not same_url:
            continue
        if len(same_url) != 1 or _content(same_url[0]) != content:
            return False
        occurrences.append(raw)

    # The old DAO never updated a row for a repeated UDID. A uniquely linked
    # original review may therefore predate the last unchanged submission.
    # Require the earliest appearance to be the source, in this same edition,
    # with the review created before the very next raw (not just the next
    # occurrence of this URL). Later submissions must not contradict it.
    original = occurrences[0]
    if any(
        raw.invalidated or raw.vote_year is not None
        or not start <= _utc(raw.created_at) < end
        for raw in occurrences
    ):
        return False
    if created < _utc(original.created_at):
        return False
    subsequent = [raw for raw in raws if _utc(raw.created_at) > _utc(original.created_at)]
    if subsequent and created >= min(_utc(raw.created_at) for raw in subsequent):
        return False
    # Equal timestamps with other raw rows make the source interval ambiguous.
    if sum(_utc(raw.created_at) == _utc(original.created_at) for raw in raws) != 1:
        return False
    return True


def _match_item(
    item: Any,
    raws: list[RawDojinSubmit],
    nominations: list[DojinNomination],
    start: datetime,
    end: datetime,
) -> tuple[DojinNomination | None, str | None]:
    content = _content(item)
    if content is None:
        return None, "invalid_payload_content"
    candidates = [n for n in nominations if n.url == content[0]]
    if len(candidates) != 1:
        return None, "missing_or_ambiguous_review"
    nomination = candidates[0]
    if (
        nomination.vote_year is not None
        or nomination.slot is not None
        or not nomination.udid
        or not nomination.udid.strip()
        or tuple(getattr(nomination, field) for field in _CONTENT_FIELDS) != content
        or not start <= _utc(nomination.created_at) < end
        or nomination.status not in {"pending", "approved", "rejected"}
        or (
            nomination.status in {"approved", "rejected"}
            and (nomination.reviewed_at is None or not nomination.reviewed_by)
        )
        or (
            nomination.reviewed_at is not None
            and _utc(nomination.reviewed_at) < _utc(nomination.created_at)
        )
    ):
        return None, "unproven_review"
    if sum(n.udid == nomination.udid for n in nominations) != 1:
        return None, "duplicate_work"
    if not _source_is_proven(content, nomination, raws, start, end):
        return None, "ambiguous_raw_source"
    return nomination, None


async def reconcile(
    session: AsyncSession,
    *,
    year: int,
    start: datetime,
    end: datetime,
    commit: bool = False,
) -> dict:
    """Inspect and optionally update one edition; one atomic transaction."""
    if year <= 0 or start.utcoffset() is None or end.utcoffset() is None or start >= end:
        raise ValueError("positive edition and nonempty timezone-aware window required")

    voter_ids = (await session.scalars(
        select(DojinNomination.vote_id)
        .where(DojinNomination.vote_year.is_(None), DojinNomination.slot.is_(None))
        .distinct()
        .order_by(DojinNomination.vote_id)
    )).all()
    planned = []
    unresolved = []
    for voter_id in voter_ids:
        # Online submissions/reviews use the same User -> nominations lock
        # order. Operationally this command still requires writes to be paused.
        user_stmt = select(User.id).where(User.id == voter_id, User.removed.is_(False))
        nom_stmt = (
            select(DojinNomination)
            .where(DojinNomination.vote_id == voter_id)
            .order_by(DojinNomination.id)
        )
        raw_stmt = (
            select(RawDojinSubmit)
            .options(load_only(
                RawDojinSubmit.id, RawDojinSubmit.attempt,
                RawDojinSubmit.created_at, RawDojinSubmit.payload,
                RawDojinSubmit.vote_year, RawDojinSubmit.invalidated,
            ))
            .where(RawDojinSubmit.vote_id == voter_id)
            .order_by(
                func.coalesce(RawDojinSubmit.attempt, 0).desc(),
                RawDojinSubmit.created_at.desc(),
                RawDojinSubmit.id.desc(),
            )
        )
        if commit:
            user_stmt = user_stmt.with_for_update()
            nom_stmt = nom_stmt.with_for_update()
            raw_stmt = raw_stmt.with_for_update()
        user = (await session.execute(user_stmt)).scalar_one_or_none()
        nominations = list((await session.scalars(nom_stmt)).all())
        legacy_ids = [n.id for n in nominations if n.vote_year is None and n.slot is None]
        if not legacy_ids:
            continue
        if user is None:
            unresolved.append({"nomination_ids": legacy_ids, "reason": "missing_or_removed_user"})
            continue
        raws = list((await session.scalars(raw_stmt)).all())
        reason = _batch_issue(raws, nominations, year, start, end)
        if reason:
            unresolved.append({"nomination_ids": legacy_ids, "reason": reason})
            continue
        raw = raws[0]
        assignments = []
        for slot, item in enumerate(raw.payload, start=1):
            nomination, reason = _match_item(item, raws, nominations, start, end)
            if nomination is None:
                unresolved.append({"raw_id": raw.id, "slot": slot, "reason": reason})
                continue
            assignments.append({"nomination_id": nomination.id, "slot": slot})
            if commit:
                nomination.vote_year = year
                nomination.slot = slot
        if assignments:
            if commit:
                raw.vote_year = year
            planned.append({"raw_id": raw.id, "assignments": assignments})
        matched_ids = {assignment["nomination_id"] for assignment in assignments}
        unmatched_ids = [nom_id for nom_id in legacy_ids if nom_id not in matched_ids]
        if unmatched_ids:
            unresolved.append({"nomination_ids": unmatched_ids, "reason": "unmatched_review"})

    result = {
        "mode": "commit" if commit else "dry-run",
        "vote_year": year,
        "window_start_inclusive": start.isoformat(),
        "window_end_exclusive": end.isoformat(),
        "batches": planned,
        "unresolved": unresolved,
    }
    if commit:
        await session.commit()
    else:
        await session.rollback()
    return result


async def run(*, year: int, start: datetime, end: datetime, commit: bool) -> dict:
    engine = create_async_engine(
        normalize_async_database_url(get_settings().database_url), echo=False,
        hide_parameters=True,
    )
    try:
        async with async_sessionmaker(engine)() as session:
            return await reconcile(session, year=year, start=start, end=end, commit=commit)
    finally:
        await engine.dispose()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--year", type=int, required=True)
    parser.add_argument("--window-start", type=_timestamp, required=True)
    parser.add_argument("--window-end", type=_timestamp, required=True)
    parser.add_argument(
        "--confirm-window", action="store_true", required=True,
        help="operator confirms this window belongs exclusively to the stated edition",
    )
    parser.add_argument("--commit", action="store_true", help="write assignments (default: dry-run)")
    args = parser.parse_args(argv)
    if args.year <= 0 or args.window_start >= args.window_end:
        parser.error("positive edition and a nonempty window required")
    result = asyncio.run(run(
        year=args.year, start=args.window_start, end=args.window_end, commit=args.commit,
    ))
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
