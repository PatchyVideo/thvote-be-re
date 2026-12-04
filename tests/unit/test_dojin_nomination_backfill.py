"""Offline reconciliation must preserve ambiguous and superseded legacy records."""
from datetime import datetime, timedelta, timezone

import pytest
import pytest_asyncio
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from scripts.backfill_dojin_nomination_slots import reconcile
from src.db_model import Base, DojinNomination, RawDojinSubmit, User

START = datetime(2026, 10, 1, tzinfo=timezone.utc)
END = START + timedelta(days=10)
SUBMITTED = START + timedelta(hours=1)


@pytest_asyncio.fixture
async def session():
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    async with engine.begin() as conn:
        await conn.run_sync(
            lambda sync_conn: Base.metadata.create_all(
                sync_conn, tables=[
                    User.__table__, RawDojinSubmit.__table__, DojinNomination.__table__
                ]
            )
        )
    async with async_sessionmaker(engine, expire_on_commit=False)() as db:
        db.add(User(id="voter", removed=False))
        await db.commit()
        yield db
    await engine.dispose()


def item(number):
    return {
        "url": f"https://example.org/work/{number}",
        "title": f"work {number}",
        "author": "creator",
        "dojin_type": "Video",
        "image_url": None,
        "reason": "reason",
    }


def raw(attempt, payload, timestamp=SUBMITTED, **kwargs):
    return RawDojinSubmit(
        vote_id="voter", attempt=attempt, created_at=timestamp, payload=payload, **kwargs,
    )


def nomination(number, timestamp=SUBMITTED + timedelta(seconds=1), **kwargs):
    fields = {"udid": f"unique-{number}", "status": "approved",
              "reviewed_at": timestamp + timedelta(hours=1), "reviewed_by": "reviewer"}
    fields.update(kwargs)
    return DojinNomination(vote_id="voter", created_at=timestamp, **item(number), **fields)


async def run(session, *, commit=False):
    return await reconcile(session, year=12, start=START, end=END, commit=commit)


async def rows(session):
    return (
        list((await session.scalars(select(RawDojinSubmit).order_by(RawDojinSubmit.id))).all()),
        list((await session.scalars(select(DojinNomination).order_by(DojinNomination.id))).all()),
    )


@pytest.mark.asyncio
async def test_dry_run_commit_and_withdrawal_rerun(session):
    old_time = SUBMITTED - timedelta(days=1)
    session.add_all([
        raw(1, [item(1)], old_time),
        raw(2, [item(3), item(2)]),
        nomination(1, old_time + timedelta(seconds=1)),
        nomination(2, status="rejected", reject_reason="prior review"),
        nomination(3),
    ])
    await session.commit()

    preview = await run(session)
    assert preview["batches"] == [
        {"raw_id": 2, "assignments": [
            {"nomination_id": 3, "slot": 1},
            {"nomination_id": 2, "slot": 2},
        ]}
    ]
    raws, noms = await rows(session)
    assert all(r.vote_year is None for r in raws)
    assert all(n.vote_year is None and n.slot is None for n in noms)

    applied = await run(session, commit=True)
    assert applied["batches"] == preview["batches"]
    raws, noms = await rows(session)
    assert [r.vote_year for r in raws] == [None, 12]
    assert [(n.vote_year, n.slot) for n in noms] == [(None, None), (12, 2), (12, 1)]
    assert noms[1].status == "rejected"
    assert noms[1].reject_reason == "prior review"
    assert noms[1].reviewed_by == "reviewer"
    assert noms[2].status == "approved"

    # A withdrawn slot remains historical; reruns cannot activate it.
    noms[2].slot = None
    await session.commit()
    again = await run(session, commit=True)
    assert again["batches"] == []
    _, noms = await rows(session)
    assert noms[2].slot is None


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "case",
    ["latest_invalidated", "latest_outside_window", "already_published",
     "withdrawn_history", "old_review", "missing_udid", "duplicate_url", "mismatch",
     "contradictory_prior_submission", "late_review_from_prior_raw", "too_many", "raw_order_tie"],
)
async def test_ambiguous_batch_is_not_backfilled(session, case):
    previous = SUBMITTED - timedelta(minutes=10)
    payload = [item(1)]
    legacy = nomination(1)
    new_raw = raw(2, payload)
    entries = [new_raw, legacy]
    if case == "latest_invalidated":
        entries += [raw(3, [item(2)], SUBMITTED + timedelta(minutes=1), invalidated=True)]
    elif case == "latest_outside_window":
        entries += [raw(3, [item(2)], END)]
    elif case == "already_published":
        entries += [raw(3, [item(2)], SUBMITTED + timedelta(minutes=1), vote_year=12)]
    elif case == "withdrawn_history":
        entries += [nomination(2, vote_year=12, slot=None)]
    elif case == "old_review":
        legacy.created_at = previous
    elif case == "missing_udid":
        legacy.udid = None
    elif case == "duplicate_url":
        another = nomination(2, previous)
        another.url = legacy.url
        entries.append(another)
    elif case == "mismatch":
        legacy.reason = "different content"
    elif case == "contradictory_prior_submission":
        other_content = {**item(1), "reason": "old reason"}
        entries += [raw(1, [other_content], previous)]
    elif case == "late_review_from_prior_raw":
        entries += [raw(1, payload, previous)]
    elif case == "too_many":
        new_raw.payload = [item(n) for n in range(6)]
    elif case == "raw_order_tie":
        entries += [raw(2, [item(2)], previous)]

    session.add_all(entries)
    await session.commit()
    result = await run(session, commit=True)
    assert result["batches"] == []
    assert result["unresolved"]
    assert legacy.vote_year is None and legacy.slot is None
    assert new_raw.vote_year is None


@pytest.mark.asyncio
async def test_partial_batch_preserves_original_slots_and_allows_same_title(session):
    second = {**item(2), "title": item(1)["title"]}
    fourth = {**item(4), "title": item(1)["title"]}
    known = nomination(2)
    known.title = second["title"]
    unresolved = nomination(3, udid=None)
    same_title = nomination(4)
    same_title.title = fourth["title"]
    session.add_all([
        raw(1, [item(1), second, item(3), fourth]),
        known, unresolved, same_title,
    ])
    await session.commit()

    preview = await run(session)
    assert preview["batches"][0]["assignments"] == [
        {"nomination_id": 1, "slot": 2},
        {"nomination_id": 3, "slot": 4},
    ]
    assert {entry["slot"] for entry in preview["unresolved"] if "slot" in entry} == {1, 3}

    applied = await run(session, commit=True)
    assert preview["batches"] == applied["batches"]
    raws, noms = await rows(session)
    assert raws[0].vote_year == 12
    assert [(n.vote_year, n.slot) for n in noms] == [(12, 2), (None, None), (12, 4)]
    assert noms[1].status == "approved"

    # A later forensic repair must not cause an automatic rerun to
    # fill a previously unresolved slot or reactivate a withdrawn one.
    noms[1].udid = "now-known"
    noms[0].slot = None
    await session.commit()
    again = await run(session, commit=True)
    assert again["batches"] == []
    _, noms = await rows(session)
    assert [(n.vote_year, n.slot) for n in noms] == [(12, None), (None, None), (12, 4)]


@pytest.mark.asyncio
async def test_repeated_unchanged_submission_inherits_proven_original_review(session):
    previous = SUBMITTED - timedelta(minutes=10)
    session.add_all([
        raw(1, [item(1)], previous),
        raw(2, [item(2), item(1)]),
        nomination(1, timestamp=previous + timedelta(seconds=1), status="rejected",
                   reject_reason="prior review"),
        nomination(2),
    ])
    await session.commit()
    applied = await run(session, commit=True)
    assert applied["batches"][0]["assignments"] == [
        {"nomination_id": 2, "slot": 1},
        {"nomination_id": 1, "slot": 2},
    ]
    raws, noms = await rows(session)
    assert [r.vote_year for r in raws] == [None, 12]
    assert noms[0].status == "rejected"
    assert noms[0].reject_reason == "prior review"


@pytest.mark.asyncio
async def test_duplicate_work_slots_do_not_block_other_works(session):
    duplicated = nomination(1)
    session.add_all([
        raw(1, [item(1), None, item(1), item(2)]),
        duplicated,
        nomination(2),
    ])
    await session.commit()
    applied = await run(session, commit=True)
    assert applied["batches"][0]["assignments"] == [{"nomination_id": 2, "slot": 4}]
    assert duplicated.vote_year is None and duplicated.slot is None
