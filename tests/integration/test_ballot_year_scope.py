"""The same voter may submit independently in successive elections."""

import pytest
from sqlalchemy import select

from scripts.generate_mock_votes import wipe_mock_rows
from src.apps.admin.monitor.dao import MonitorDAO
from src.apps.admin.monitor.service import MonitorService
from src.apps.admin.service import AdminService
from src.apps.result.compute_dao import ComputeDAO
from src.apps.result.compute_service import ComputeService
from src.apps.submit.dao import SubmitDAO
from src.common.config import get_settings
from src.db_model.raw_submit import RawCharacterSubmit, RawDojinSubmit


@pytest.mark.asyncio
async def test_rollover_read_write_count_invalidate_and_export(session, patch_redis):
    from src.db_model.user import User
    session.add(User(id="alice"))
    await session.commit()
    old = SubmitDAO(session, 12)
    current = SubmitDAO(session, 13)
    row = {"vote_id": "alice", "user_ip": "test-ip", "payload": [{"id": "1"}],
           "additional_fingreprint": "device", "fill_duration_ms": 100}
    old_id = await old.create_character_submit(row)
    session.add(RawCharacterSubmit(**{**row, "vote_id": "unknown-year"}))
    await session.commit()
    assert await current.get_character_submit("alice") is None
    assert not any((await current.has_submit("alice")).values())
    assert (await current.get_statistics())["num_user"] == 0

    new_id = await current.create_character_submit({**row, "fill_duration_ms": 200})
    first = await current.get_character_submit("alice")
    assert first["attempt"] == 1
    last_id = await current.create_character_submit({**row, "fill_duration_ms": 300,
                                                     "payload": [{"id": "2"}]})
    last = await current.get_character_submit("alice")
    assert last["attempt"] == 2
    assert (await session.get(RawCharacterSubmit, last_id)).fill_duration_ms == 200
    assert (await old.get_character_submit("alice"))["attempt"] == 1

    await old.save_nomination_ballot([], [], {**row, "vote_year": 12})
    await current.save_nomination_ballot([], [], {**row, "vote_year": 13})
    assert list(await session.scalars(select(RawDojinSubmit.attempt)
                                      .order_by(RawDojinSubmit.id))) == [1, 1]
    await old.create_music_submit(row)
    await old.create_cp_submit(row)
    await old.create_paper_submit(
        {"vote_id": "alice", "user_ip": "", "papers_json": "{}"}
    )
    assert await current.get_music_submit("alice") is None
    assert await current.get_cp_submit("alice") is None
    assert await current.get_paper_submit("alice") is None
    stats = await current.get_statistics()
    assert stats["num_user"] == stats["num_character"] == 1
    assert stats["num_finished_paper"] == stats["num_cp"] == stats["num_music"] == 0

    monitor = MonitorDAO(session, 13)
    assert await monitor.category_totals() == {
        "character": 1, "cp": 0, "music": 0, "dojin": 1,
    }
    votes_by_category = await monitor.account_votes("alice")
    assert [r["id"] for r in votes_by_category["character"]] == [last_id, new_id]
    assert not any((await monitor.account_votes("unknown-year")).values())
    assert await monitor.group_members("ip", "test-ip") == ["alice"]
    assert not await monitor.set_invalidated("character", old_id, True)
    assert await monitor.set_invalidated("character", last_id, True)
    compute = ComputeDAO(session)
    assert not await compute.load_char_votes(13)
    assert not await compute.load_char_history(13)
    assert len(await compute.load_char_votes(12)) == 1
    assert len(await compute.load_char_history(12)) == 1

    settings = get_settings().model_copy(update={"vote_year": 13})
    service = ComputeService(compute, patch_redis, settings)
    admin = AdminService(service, compute, session)
    assert (await admin.get_stats(13))["submissions"]["music"] == 0
    assert (await admin.get_stats(12))["submissions"]["music"] == 1
    for year, count in [(12, 1), (13, 2)]:
        lines = [line async for line in admin.export_votes_csv(year, "character")]
        assert len(lines) == 1 + count
        assert all('unknown-year' not in line for line in lines)
        scoped_settings = settings.model_copy(update={"vote_year": year})
        svc = MonitorService(session, patch_redis, scoped_settings)
        overview = await svc.overview()
        assert overview.category_totals["music"] == (1 if year == 12 else 0)


@pytest.mark.asyncio
async def test_mock_wipe_only_affects_one_election(session):
    for year in (12, 13, None):
        session.add(RawCharacterSubmit(vote_year=year, vote_id="mock-1",
                                       user_ip="", payload=[]))
    await session.commit()
    assert (await wipe_mock_rows(session, 13))["char"] == 1
    years = await session.scalars(select(RawCharacterSubmit.vote_year))
    assert set(years) == {12, None}
