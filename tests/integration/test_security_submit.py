"""Integration tests for Block 1 security: vote gate + nomination orchestration."""
from datetime import datetime, timezone
from types import SimpleNamespace

import pytest

from src.common.config import get_settings
from src.db_model.user import User
from src.apps.submit.schemas import (
    CharacterSubmit,
    CharacterSubmitRest,
    CPSubmit,
    CPSubmitRest,
    DojinSubmit,
    DojinSubmitRest,
    MusicSubmit,
    MusicSubmitRest,
    PaperSubmitRest,
    SubmitMetadata,
)


def _scraper_returning(udid, ptime):
    """A stub scraper whose scrape_url returns a RespBody-like object."""

    class _Stub:
        async def scrape_url(self, url):
            data = SimpleNamespace(udid=udid, ptime=ptime)
            return SimpleNamespace(status="ok", data=data)

    return _Stub()


def _scraper_failing():
    class _Stub:
        async def scrape_url(self, url):
            raise RuntimeError("scrape failed")

    return _Stub()


# ── vote gate ──────────────────────────────────────────────────────────────

@pytest.mark.asyncio
async def test_character_gate_blocks_without_paper(session):
    from src.apps.submit.dao import SubmitDAO
    from src.apps.submit.service import (
        QuestionnaireNotCompletedError,
        SubmitService,
    )

    session.add(User(id="u1"))
    await session.commit()
    svc = SubmitService(SubmitDAO(session))
    data = CharacterSubmitRest(
        characters=[CharacterSubmit(id="c1")],
        meta=SubmitMetadata(vote_id="u1"),
    )
    with pytest.raises(QuestionnaireNotCompletedError):
        await svc.submit_character(data)


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["character", "music", "cp"])
async def test_legacy_paper_does_not_unlock_voting_or_write_votes(session, kind):
    from sqlalchemy import select

    from src.apps.submit.dao import SubmitDAO
    from src.apps.submit.service import QuestionnaireNotCompletedError, SubmitService
    from src.db_model.raw_submit import RawCharacterSubmit, RawCPSubmit, RawMusicSubmit

    session.add(User(id="u2"))
    await session.commit()
    dao = SubmitDAO(session)
    svc = SubmitService(dao)
    await svc.submit_paper(
        PaperSubmitRest(
            papers_json='[{"id": 1, "answer": [1]}]',
            meta=SubmitMetadata(vote_id="u2"),
        )
    )
    meta = SubmitMetadata(vote_id="u2")
    data, model = {
        "character": (
            CharacterSubmitRest(characters=[CharacterSubmit(id="c1")], meta=meta),
            RawCharacterSubmit,
        ),
        "music": (
            MusicSubmitRest(music=[MusicSubmit(id="m1")], meta=meta),
            RawMusicSubmit,
        ),
        "cp": (
            CPSubmitRest(cps=[CPSubmit(id_a="c1", id_b="c2")], meta=meta),
            RawCPSubmit,
        ),
    }[kind]
    with pytest.raises(QuestionnaireNotCompletedError):
        await getattr(svc, f"submit_{kind}")(data)
    assert (await session.execute(select(model))).scalars().all() == []


@pytest.mark.asyncio
async def test_empty_paper_does_not_unlock_gate(session):
    """R-03: a stored ``"{}"`` row (or a voided one) must not pass the gate.

    The write path rejects it now, so the row is inserted directly — that is
    exactly the "historical rows already in the DB" case the read side guards.
    """
    from src.apps.submit.dao import SubmitDAO
    from src.apps.submit.service import (
        QuestionnaireNotCompletedError,
        SubmitService,
    )
    from src.db_model.raw_submit import RawPaperSubmit

    session.add_all([User(id="u-legacy-empty"), User(id="u-legacy-voided")])
    session.add(RawPaperSubmit(
        vote_year=2026, vote_id="u-legacy-empty", papers_json="{}", invalidated=False,
    ))
    session.add(RawPaperSubmit(
        vote_year=2026, vote_id="u-legacy-voided", papers_json='{"q": 1}',
        invalidated=True,
    ))
    await session.commit()

    svc = SubmitService(SubmitDAO(session))
    for vote_id in ("u-legacy-empty", "u-legacy-voided"):
        with pytest.raises(QuestionnaireNotCompletedError):
            await svc.submit_character(CharacterSubmitRest(
                characters=[CharacterSubmit(id="c1")],
                meta=SubmitMetadata(vote_id=vote_id),
            ))


# ── nomination orchestration ───────────────────────────────────────────────

def _settings(allowlist_raw=None):
    return SimpleNamespace(
        vote_year=get_settings().vote_year,
        nomination_start_iso="2026-01-01T00:00:00+00:00",
        nomination_end_iso="2026-12-31T23:59:59+00:00",
        work_eligible_start_iso=None,
        work_eligible_end_iso=None,
        dojin_domain_allowlist=(
            [d.strip() for d in allowlist_raw.split(",")] if allowlist_raw else []
        ),
    )


def _dojin(url, title="t"):
    return DojinSubmit(
        dojin_type="VIDEO", url=url, title=title, author="a", reason="r"
    )


@pytest.mark.asyncio
async def test_nomination_all_accepted(session):
    session.add(User(id="n1"))
    await session.commit()
    from src.apps.submit.dao import SubmitDAO
    from src.apps.submit.service import SubmitService

    svc = SubmitService(SubmitDAO(session))
    data = DojinSubmitRest(
        dojins=[_dojin("https://bilibili.com/v/1")],
        meta=SubmitMetadata(vote_id="n1"),
    )
    now = datetime(2026, 6, 1, tzinfo=timezone.utc)
    result = await svc.submit_dojin_nominations(
        data, _settings(), _scraper_returning("udid-1", "2026-03-01"), now=now
    )
    assert result.accepted == 1
    assert result.rejected == []
    from sqlalchemy import select
    from src.db_model.raw_submit import RawDojinSubmit
    current = await svc.submit_dao.current_nominations("n1", svc.submit_dao.vote_year)
    await svc.submit_dao.set_nomination_status(
        current[0].id, "approved", "reviewer", None, vote_year=svc.submit_dao.vote_year
    )
    retry = await svc.submit_dojin_nominations(
        data, _settings(), _scraper_returning("udid-1", "2026-03-01"), now=now
    )
    assert retry.accepted == 0 and len(retry.skipped) == 1
    assert (await session.scalars(select(RawDojinSubmit.attempt))).all() == [1]
    current = await svc.submit_dao.current_nominations("n1", svc.submit_dao.vote_year)
    assert current[0].status == "approved"


@pytest.mark.asyncio
async def test_nomination_domain_rejected(session):
    session.add(User(id="n2"))
    await session.commit()
    from src.apps.submit.dao import SubmitDAO
    from src.apps.submit.service import SubmitService

    svc = SubmitService(SubmitDAO(session))
    data = DojinSubmitRest(
        dojins=[_dojin("https://evil.com/v/1")],
        meta=SubmitMetadata(vote_id="n2"),
    )
    now = datetime(2026, 6, 1, tzinfo=timezone.utc)
    result = await svc.submit_dojin_nominations(
        data, _settings("bilibili.com"),
        _scraper_returning("udid-2", "2026-03-01"), now=now,
    )
    assert result.accepted == 0
    assert len(result.rejected) == 1
    assert "域名" in result.rejected[0].reason
    from sqlalchemy import select
    from src.db_model import RawDojinSubmit, SecurityEvent

    assert await session.scalar(select(RawDojinSubmit.id)) is None
    event = (await session.scalars(select(SecurityEvent))).one()
    assert (event.outcome, event.reason_code) == ("rejected", "NOMINATION_REJECTED")


@pytest.mark.asyncio
async def test_nomination_duplicate_skipped(session):
    session.add(User(id="n3"))
    await session.commit()
    from src.apps.submit.dao import SubmitDAO
    from src.apps.submit.service import SubmitService

    svc = SubmitService(SubmitDAO(session))
    now = datetime(2026, 6, 1, tzinfo=timezone.utc)
    data = DojinSubmitRest(
        dojins=[
            _dojin("https://bilibili.com/v/1", "first"),
            _dojin("https://bilibili.com/v/1", "dup"),
        ],
        meta=SubmitMetadata(vote_id="n3"),
    )
    result = await svc.submit_dojin_nominations(
        data, _settings(), _scraper_returning("same-udid", "2026-03-01"), now=now
    )
    assert result.accepted == 1
    assert len(result.skipped) == 1


@pytest.mark.asyncio
async def test_nomination_scraper_failure_still_pending(session):
    session.add(User(id="n4"))
    await session.commit()
    from src.apps.submit.dao import SubmitDAO
    from src.apps.submit.service import SubmitService

    svc = SubmitService(SubmitDAO(session))
    now = datetime(2026, 6, 1, tzinfo=timezone.utc)
    data = DojinSubmitRest(
        dojins=[_dojin("https://bilibili.com/v/1")],
        meta=SubmitMetadata(vote_id="n4"),
    )
    result = await svc.submit_dojin_nominations(
        data, _settings(), _scraper_failing(), now=now
    )
    # scraper failed → udid None → still accepted (pending manual review)
    assert result.accepted == 1


@pytest.mark.asyncio
async def test_nomination_closed_window(session):
    from src.apps.submit.dao import SubmitDAO
    from src.apps.submit.service import NominationClosedError, SubmitService

    svc = SubmitService(SubmitDAO(session))
    data = DojinSubmitRest(
        dojins=[_dojin("https://bilibili.com/v/1")],
        meta=SubmitMetadata(vote_id="n5"),
    )
    after = datetime(2027, 6, 1, tzinfo=timezone.utc)
    with pytest.raises(NominationClosedError):
        await svc.submit_dojin_nominations(
            data, _settings(), _scraper_returning("u", "2026-01-01"), now=after
        )


@pytest.mark.asyncio
async def test_nomination_not_configured(session):
    from src.apps.submit.dao import SubmitDAO
    from src.apps.submit.service import (
        NominationNotConfiguredError,
        SubmitService,
    )

    svc = SubmitService(SubmitDAO(session))
    data = DojinSubmitRest(
        dojins=[_dojin("https://bilibili.com/v/1")],
        meta=SubmitMetadata(vote_id="n6"),
    )
    s = SimpleNamespace(
        nomination_start_iso=None, nomination_end_iso=None,
        work_eligible_start_iso=None, work_eligible_end_iso=None,
        dojin_domain_allowlist=[],
    )
    now = datetime(2026, 6, 1, tzinfo=timezone.utc)
    with pytest.raises(NominationNotConfiguredError):
        await svc.submit_dojin_nominations(
            data, s, _scraper_returning("u", "2026-01-01"), now=now
        )


# ── R-06: the GraphQL nomination path now runs validate_dojin ─────────────

@pytest.mark.asyncio
async def test_nomination_more_than_five_rejected_before_write(session):
    """PRD 2.6: only 5 nomination slots. Validation must run *before* the
    archival raw_dojin write, so a rejected batch leaves no trace."""
    from src.apps.submit.dao import SubmitDAO
    from src.apps.submit.service import SubmitService

    svc = SubmitService(SubmitDAO(session))
    now = datetime(2026, 6, 1, tzinfo=timezone.utc)
    data = DojinSubmitRest(
        dojins=[_dojin(f"https://bilibili.com/v/{i}") for i in range(6)],
        meta=SubmitMetadata(vote_id="n7"),
    )
    with pytest.raises(ValueError, match=r"\[1,5\]"):
        await svc.submit_dojin_nominations(
            data, _settings(), _scraper_returning("u", "2026-01-01"), now=now
        )
    assert (await svc.get_dojin_submit("n7")).dojins == []


@pytest.mark.asyncio
async def test_nomination_overlong_title_rejected(session):
    """title/author are VARCHAR(512) on PG; PRD caps them lower (256/128)."""
    from src.apps.submit.dao import SubmitDAO
    from src.apps.submit.service import SubmitService

    svc = SubmitService(SubmitDAO(session))
    now = datetime(2026, 6, 1, tzinfo=timezone.utc)
    data = DojinSubmitRest(
        dojins=[_dojin("https://bilibili.com/v/1", title="x" * 257)],
        meta=SubmitMetadata(vote_id="n8"),
    )
    with pytest.raises(ValueError, match="作品名过长"):
        await svc.submit_dojin_nominations(
            data, _settings(), _scraper_returning("u", "2026-01-01"), now=now
        )
    assert (await svc.get_dojin_submit("n8")).dojins == []
