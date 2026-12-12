"""Postgres-only regressions for atomic replacement of an account's nominations.

The tests use the migration-built schema in the CI test database and two
independent sessions so the real row locks and uniqueness constraints apply.
"""
from __future__ import annotations

import asyncio
import os
import uuid
from datetime import datetime, timezone
from types import SimpleNamespace

import pytest
import pytest_asyncio
from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from src.apps.submit.dao import SubmitDAO
from src.apps.submit.schemas import DojinSubmit, DojinSubmitRest, SubmitMetadata
from src.apps.submit.service import SubmitService
from src.db_model import DojinNomination, RawDojinSubmit, SecurityEvent, User
from src.db_model.questionnaire_def import PaperAnswer
from src.db_model.raw_submit import RawCharacterSubmit

_URL = os.environ.get("DATABASE_URL", "")
pytestmark = pytest.mark.skipif(
    not _URL.startswith("postgresql"), reason="requires a Postgres DATABASE_URL"
)

YEAR = 12
NOW = datetime(2026, 6, 1, tzinfo=timezone.utc)
SETTINGS = SimpleNamespace(
    vote_year=YEAR,
    nomination_start_iso="2026-01-01T00:00:00Z",
    nomination_end_iso="2026-12-31T23:59:59Z",
    work_eligible_start_iso=None,
    work_eligible_end_iso=None,
    dojin_domain_allowlist=["example.com"],
)


@pytest_asyncio.fixture
async def pg_account():
    engine = create_async_engine(_URL)
    maker = async_sessionmaker(engine, expire_on_commit=False)
    vote_id = f"nomination-test-{uuid.uuid4()}"
    try:
        async with maker() as session:
            session.add(User(id=vote_id))
            await session.commit()
        yield maker, vote_id
    finally:
        async with maker() as session:
            for model in (
                DojinNomination, RawDojinSubmit, RawCharacterSubmit, PaperAnswer,
            ):
                await session.execute(delete(model).where(model.vote_id == vote_id))
            await session.execute(delete(SecurityEvent).where(SecurityEvent.user_id == vote_id))
            await session.execute(delete(User).where(User.id == vote_id))
            await session.commit()
        await engine.dispose()


class Scraper:
    def __init__(self, barrier: asyncio.Barrier | None = None):
        self.barrier = barrier

    async def scrape_url(self, url: str):
        if self.barrier is not None:
            # Start both independent submissions together before any write.
            barrier, self.barrier = self.barrier, None
            await barrier.wait()
        return SimpleNamespace(data=SimpleNamespace(
            udid=url.rsplit("/", 1)[-1], ptime="2026-03-01"
        ))


def work(name: str, reason: str = "r") -> DojinSubmit:
    return DojinSubmit(
        dojin_type="VIDEO", url=f"https://example.com/{name}",
        title=name, author="author", reason=reason,
    )


async def submit(maker, vote_id, items, scraper=None):
    async with maker() as session:
        return await SubmitService(SubmitDAO(session, YEAR)).submit_dojin_nominations(
            DojinSubmitRest(dojins=items, meta=SubmitMetadata(vote_id=vote_id)),
            SETTINGS, scraper or Scraper(), now=NOW,
        )


@pytest.mark.asyncio
async def test_concurrent_ballots_are_complete_and_serialized(pg_account):
    maker, vote_id = pg_account
    barrier = asyncio.Barrier(2)

    left, right = await asyncio.wait_for(asyncio.gather(
        submit(maker, vote_id, [work("A"), work("B")], Scraper(barrier)),
        submit(maker, vote_id, [work("B"), work("C")], Scraper(barrier)),
    ), timeout=15)
    assert all(
        r.accepted + len(r.skipped) == 2 and not r.rejected for r in (left, right)
    )
    assert left.accepted + right.accepted == 3

    async with maker() as session:
        slots = await SubmitDAO(session, YEAR).current_nominations(vote_id, YEAR)
        titles = [row.title for row in slots]
        assert titles in (["A", "B"], ["B", "C"])
        assert [row.slot for row in slots] == [1, 2]

        archive = list((await session.scalars(select(RawDojinSubmit).where(
            RawDojinSubmit.vote_id == vote_id,
            RawDojinSubmit.vote_year == YEAR,
        ).order_by(RawDojinSubmit.attempt))).all())
        assert [row.attempt for row in archive] == [1, 2]
        assert [item["title"] for item in archive[-1].payload] == titles


@pytest.mark.asyncio
async def test_reorder_preserves_reviews_and_edit_preserves_history(pg_account):
    maker, vote_id = pg_account
    result = await submit(maker, vote_id, [work("A"), work("B")])
    assert result.accepted == 2
    async with maker() as session:
        dao = SubmitDAO(session, YEAR)
        a, b = await dao.current_nominations(vote_id, YEAR)
        a_id, b_id = a.id, b.id
        assert await dao.set_nomination_status(
            a_id, "approved", "reviewer", None, vote_year=YEAR
        )
        assert await dao.set_nomination_status(
            b_id, "rejected", "reviewer", "reason B", vote_year=YEAR
        )

    await submit(maker, vote_id, [work("B"), work("A")])
    async with maker() as session:
        dao = SubmitDAO(session, YEAR)
        b, a = await dao.current_nominations(vote_id, YEAR)
        assert (b.id, a.id) == (b_id, a_id)
        assert (b.status, a.status) == ("rejected", "approved")
        assert b.reject_reason == "reason B"

    await submit(maker, vote_id, [work("B"), work("A", reason="edited")])
    async with maker() as session:
        dao = SubmitDAO(session, YEAR)
        b, edited = await dao.current_nominations(vote_id, YEAR)
        assert b.id == b_id and b.status == "rejected"
        assert edited.id != a_id and edited.status == "pending"
        assert edited.reason == "edited"
        old_a = await session.get(DojinNomination, a_id)
        assert old_a.slot is None and old_a.status == "approved"
        assert old_a.reason == "r"
        assert old_a.reviewed_by == "reviewer"


@pytest.mark.asyncio
async def test_same_account_concurrent_snapshot_retries(pg_account):
    """Two independent transactions keep one snapshot for each identical retry."""
    from src.apps.questionnaire.dao import QuestionnaireDAO

    maker, vote_id = pg_account

    async def character(reason: str):
        async with maker() as session:
            return await SubmitDAO(session, YEAR).create_character_submit({
                "vote_id": vote_id, "user_ip": "", "payload": [
                    {"id": "candidate", "reason": reason, "first": True}
                ],
            })

    async def questionnaire(text: str):
        async with maker() as session:
            return await QuestionnaireDAO(session).replace_answers(vote_id, YEAR, [{
                "questionnaire_id": 1, "group_id": 1, "active_question_id": 1,
                "selected_option_ids": [], "input_text": text,
            }])

    a, b, _, _ = await asyncio.wait_for(asyncio.gather(
        character("initial"), character("initial"),
        questionnaire("initial"), questionnaire("initial"),
    ), timeout=15)
    assert a == b
    await asyncio.wait_for(asyncio.gather(
        character("edited"), questionnaire("edited"),
    ), timeout=15)

    async with maker() as session:
        votes = (await session.scalars(select(RawCharacterSubmit).where(
            RawCharacterSubmit.vote_id == vote_id,
        ).order_by(RawCharacterSubmit.attempt))).all()
        papers = (await session.scalars(select(PaperAnswer).where(
            PaperAnswer.vote_id == vote_id,
        ).order_by(PaperAnswer.attempt))).all()
        assert [r.attempt for r in votes] == [1, 2]
        assert [r.attempt for r in papers] == [1, 2]
