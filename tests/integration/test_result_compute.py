"""Integration tests: full compute pipeline using SQLite + fakeredis."""

from __future__ import annotations

import os
from datetime import datetime, timezone

import pytest
import pytest_asyncio
from freezegun import freeze_time

try:
    import fakeredis.aioredis as fakeredis_aioredis
    FakeRedis = fakeredis_aioredis.FakeRedis
except ImportError:
    import fakeredis
    FakeRedis = fakeredis.aioredis.FakeRedis

from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from tests.integration.conftest import seed_voteables_from_snapshot

from src.apps.result.compute_dao import ComputeDAO
from src.apps.result.compute_service import ComputeService
from src.apps.result.dao import ResultDAO, ResultNotComputedError
from src.apps.result.whitelist import load_whitelist_db
from src.common.config import Settings
from src.db_model.base import Base
from src.db_model.questionnaire_def import OptionDef, PaperAnswer, QuestionDef
from src.db_model.raw_submit import RawCharacterSubmit

os.environ.setdefault("DATABASE_URL", "sqlite+aiosqlite:///:memory:")
os.environ.setdefault("REDIS_URL", "redis://localhost:6379/15")
os.environ.setdefault("JWT_SECRET_KEY", "test-key")
os.environ.setdefault("VOTE_START_ISO", "2026-01-01T00:00:00Z")
os.environ.setdefault("VOTE_END_ISO", "2026-12-31T23:59:59Z")


@pytest_asyncio.fixture
async def engine():
    eng = create_async_engine("sqlite+aiosqlite:///:memory:", future=True)
    async with eng.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    yield eng
    await eng.dispose()


@pytest_asyncio.fixture
async def session(engine) -> AsyncSession:
    maker = async_sessionmaker(bind=engine, class_=AsyncSession, expire_on_commit=False)
    async with maker() as s:
        yield s


@pytest_asyncio.fixture
def fake_redis():
    return FakeRedis(decode_responses=True)


@pytest_asyncio.fixture
def settings():
    s = Settings()
    s.__dict__["vote_year"] = 2026
    s.__dict__["vote_start_iso"] = "2026-01-01T00:00:00Z"
    s.__dict__["vote_end_iso"] = "2026-12-31T23:59:59Z"
    s.__dict__["gender_question_code"] = "11011"
    s.__dict__["gender_male_option_code"] = "1101101"
    s.__dict__["gender_female_option_code"] = "1101102"
    return s


async def _seed_data(session: AsyncSession) -> None:
    """Insert raw_* votes using real whitelist ids + a paper_answer row for gender.

    问卷 feed 读 paper_answer(B-039 结构化表,Task 2 迁移)。gender_* 配置
    (Task 3)已切到语义 code,与 feed 产出的 QuestionDef.code / OptionDef.code
    直接对应,build_segment_map 能正确判出性别。

    白名单先走 Task 4 的统一导入通道种子进 DB（Task 6 起 compute_service 只
    读 DB 白名单,JSON loader 已退役）。user-2 故意用 id1 的 ``old_id``
    (8-hex,旧前端格式)投票而不是 candidate_id——验证 DB 白名单(导入时
    old_id 已回填)下,新旧两种 id 格式的票仍归并到同一个 candidate,这是
    本次"JSON loader → DB 白名单"切换必须保持不变的核心行为(见
    task-6-brief.md 的 CRITICAL BEHAVIORAL INVARIANT)。
    """
    await seed_voteables_from_snapshot(session, "character", 2026)
    await seed_voteables_from_snapshot(session, "music", 2026)
    wl = await load_whitelist_db(session, "character", 2026)
    id1 = sorted(wl.ids)[0]
    id1_old = wl.get(id1).old_id
    session.add_all([
        RawCharacterSubmit(vote_year=2026, vote_id="user-1", attempt=1,
                           created_at=datetime(2026, 1, 2, tzinfo=timezone.utc),
                           user_ip="",
                           payload=[{"id": id1, "first": True, "reason": "love"}]),
        RawCharacterSubmit(vote_year=2026, vote_id="user-2", attempt=1,
                           created_at=datetime(2026, 1, 3, tzinfo=timezone.utc),
                           user_ip="",
                           payload=[{"id": id1_old, "first": False, "reason": None}]),
    ])
    gender_q = QuestionDef(group_id=1, type="Single", content="性别", code="11011")
    session.add(gender_q)
    await session.flush()
    opt_male = OptionDef(question_id=gender_q.id, content="男", code="1101101")
    session.add(opt_male)
    await session.flush()
    session.add(PaperAnswer(
        vote_id="user-1", vote_year=2026, questionnaire_id=1, group_id=1,
        active_question_id=gender_q.id, selected_option_ids=[opt_male.id],
    ))
    await session.commit()


@pytest.mark.asyncio
async def test_completion_batch_keeps_other_valid_questionnaires(session):
    from src.apps.questionnaire.dao import QuestionnaireDAO

    await QuestionnaireDAO(session).replace_structure_tree({"questionnaires": [
        {"id": 1, "key": "required", "required": True, "questionGroups": [
            {"id": 10, "order": 1, "questions": [
                {"id": 100, "type": "Single", "options": [
                    {"id": 1000}, {"id": 1001},
                ]},
            ]},
        ]},
        {"id": 2, "key": "optional", "questionGroups": [
            {"id": 20, "order": 1, "questions": [
                {"id": 200, "type": "Input", "options": []},
            ]},
        ]},
    ]})
    session.add_all([
        PaperAnswer(vote_id="valid", vote_year=2026, attempt=1,
                    questionnaire_id=1, group_id=10, active_question_id=100,
                    selected_option_ids=[1000]),
        PaperAnswer(vote_id="legacy-invalid", vote_year=2026, attempt=1,
                    questionnaire_id=1, group_id=10, active_question_id=100,
                    selected_option_ids=[1000, 1001]),
        PaperAnswer(vote_id="legacy-invalid", vote_year=2026, attempt=1,
                    questionnaire_id=2, group_id=20, active_question_id=200,
                    selected_option_ids=[], input_text="合法文本"),
    ])
    await session.commit()
    completed = await ComputeDAO(session).load_questionnaire_completion(2026)
    assert completed == {"required": {"valid"}, "optional": {"legacy-invalid"}}


@pytest.mark.asyncio
async def test_compute_and_read_ranking(session, fake_redis, settings):
    await _seed_data(session)
    wl = await load_whitelist_db(session, "character", 2026)
    id1 = sorted(wl.ids)[0]
    dao = ComputeDAO(session)
    svc = ComputeService(dao, fake_redis, settings)
    result = await svc.compute_all(2026)
    assert result["ok"] is True
    # 只有 id1 一个候选进榜：user-1 用 candidate_id 投,user-2 用它的 old_id
    # (8-hex)投——两种格式的票必须归并成同一个 candidate,不能拆成两条。
    assert result["counts"]["chars"] == 1

    result_dao = ResultDAO(fake_redis, settings)
    ranking, global_stats = await result_dao.get_ranking("character", [], 2026)
    assert len(ranking) == 1
    # Task 3 起 "id" 字段一律取旧语义 old_id(8-hex)，不再是投票时提交的原始
    # token（这里种子数据用的是 candidate_id 本身 id1，两者不再相等）。
    assert ranking[0]["id"] == wl.get(id1).old_id
    assert ranking[0]["name"] == wl.name_of(id1)
    # vote_count == 2 是本次切换要保住的核心不变式：user-1(candidate_id 格式)
    # + user-2(old_id/8-hex 格式)两种 id 写法的票被 DB 白名单(old_id 已由
    # Task 4 导入通道回填)正确归并到同一个 candidate，而不是各算各的。
    assert ranking[0]["rank"][0]["vote_count"] == 2
    assert ranking[0]["rank"][0]["favorite_vote_count"] == 1


@pytest.mark.asyncio
async def test_result_not_computed_error(fake_redis, settings):
    result_dao = ResultDAO(fake_redis, settings)
    with pytest.raises(ResultNotComputedError):
        await result_dao.get_ranking("character", [], 2026)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("now", "cutoff"),
    [
        ("2026-01-02T12:30:00Z", "2026-01-02T12:30:00+00:00"),
        ("2027-01-02T00:00:00Z", "2026-12-31T23:59:59+00:00"),
    ],
)
async def test_compute_saves_timeline(session, fake_redis, settings, now, cutoff):
    await _seed_data(session)
    with freeze_time(now):
        await ComputeService(ComputeDAO(session), fake_redis, settings).compute_all(2026)
    # Later config edits must not change an already computed result's dates.
    settings.__dict__["vote_start_iso"] = "2030-01-01T00:00:00Z"
    timeline = await ResultDAO(fake_redis, settings).get_timeline(2026)
    assert timeline["vote_start"] == "2026-01-01T00:00:00+00:00"
    assert timeline["vote_end"] == "2026-12-31T23:59:59+00:00"
    assert timeline["statistics_end"] == cutoff
    assert datetime.fromisoformat(timeline["generated_at"]) == datetime.fromisoformat(
        now.replace("Z", "+00:00")
    )


@pytest.mark.asyncio
async def test_timeline_missing_from_old_result_is_null(fake_redis, settings):
    await fake_redis.set("result:2026:global_stats", '{"num_vote": 1}')
    assert await ResultDAO(fake_redis, settings).get_timeline(2026) is None


@pytest.mark.asyncio
async def test_compute_global_stats(session, fake_redis, settings):
    await _seed_data(session)
    dao = ComputeDAO(session)
    svc = ComputeService(dao, fake_redis, settings)
    await svc.compute_all(2026)
    result_dao = ResultDAO(fake_redis, settings)
    stats = await result_dao.get_global_stats(2026)
    assert stats["num_char"] == 2   # user-1, user-2
    # user-1 在 paper_answer 里选了 opt_male("1101101"),gender_question_code
    # 配置("11011")与 QuestionDef.code 对应,build_segment_map 判出 male。
    assert stats["num_male"] == 1


@pytest.mark.asyncio
async def test_trend_is_net_delta_with_edit_history(session, fake_redis, settings):
    """B-050-后补2 Step 2:trend 来自 append-only 全历史的净增量。

    v-edit 在 1/2 投 id1+id2,1/5 改票只留 id1(撤掉 id2);v-keep 在 1/8
    投 id2。id2 应出现 +1(1/2)、-1(1/5)、+1(1/8) 三个桶,负桶实证改票
    可见;且每个实体全桶净和 == 终榜 vote_count(核心不变量)。
    """
    await seed_voteables_from_snapshot(session, "character", 2026)
    await seed_voteables_from_snapshot(session, "music", 2026)
    wl = await load_whitelist_db(session, "character", 2026)
    id1, id2 = sorted(wl.ids)[0], sorted(wl.ids)[1]
    session.add_all([
        RawCharacterSubmit(vote_year=2026, vote_id="v-edit", attempt=1,
                           created_at=datetime(2026, 1, 2, tzinfo=timezone.utc),
                           user_ip="",
                           payload=[{"id": id1, "first": True, "reason": None},
                                    {"id": id2, "first": False, "reason": None}]),
        RawCharacterSubmit(vote_year=2026, vote_id="v-edit", attempt=2,
                           created_at=datetime(2026, 1, 5, tzinfo=timezone.utc),
                           user_ip="",
                           payload=[{"id": id1, "first": True, "reason": None}]),
        RawCharacterSubmit(vote_year=2026, vote_id="v-keep", attempt=1,
                           created_at=datetime(2026, 1, 8, tzinfo=timezone.utc),
                           user_ip="",
                           payload=[{"id": id2, "first": True, "reason": None}]),
    ])
    await session.commit()

    dao = ComputeDAO(session)
    svc = ComputeService(dao, fake_redis, settings)
    assert (await svc.compute_all(2026))["ok"] is True

    result_dao = ResultDAO(fake_redis, settings)
    ranking, _ = await result_dao.get_ranking("character", [], 2026)
    by_name = {e["name"]: e for e in ranking}
    e1 = by_name[wl.name_of(id1)]
    e2 = by_name[wl.name_of(id2)]

    # 1/2、1/5、1/8 相对 vote_start=1/1 的小时偏移。
    h = lambda day: (day - 1) * 24  # noqa: E731
    assert e2["trend"] == [
        {"hrs": h(2), "cnt": 1}, {"hrs": h(5), "cnt": -1}, {"hrs": h(8), "cnt": 1},
    ]
    assert e1["trend"] == [{"hrs": h(2), "cnt": 1}]
    # trend_first:id2 的本命只来自 v-keep(1/8);v-edit 的本命一直是 id1。
    assert e2["trend_first"] == [{"hrs": h(8), "cnt": 1}]
    assert e1["trend_first"] == [{"hrs": h(2), "cnt": 1}]
    # 核心不变量:净增量和 == 终榜票数。
    for e in (e1, e2):
        assert sum(t["cnt"] for t in e["trend"]) == e["rank"][0]["vote_count"]


@pytest.mark.asyncio
async def test_recompute_removes_only_stale_paper_keys(session, fake_redis, settings):
    await _seed_data(session)
    await fake_redis.set("result:2026:paper:obsolete", "{}")
    await fake_redis.set("result:2025:paper:obsolete", "{}")
    await fake_redis.set("result:2026:adv:old:fp:paper:obsolete", "{}")

    await ComputeService(ComputeDAO(session), fake_redis, settings).compute_all(2026)

    assert not await fake_redis.exists("result:2026:paper:obsolete")
    assert await fake_redis.exists("result:2026:paper:11011")
    assert await fake_redis.exists("result:2025:paper:obsolete")
    assert await fake_redis.exists("result:2026:adv:old:fp:paper:obsolete")


@pytest.mark.asyncio
async def test_finalize_tied_ranking_and_reordered_snapshot(session, fake_redis, settings):
    from sqlalchemy import select
    from src.apps.admin.service import AdminService
    from src.db_model.candidate import FinalRanking

    await seed_voteables_from_snapshot(session, "character", 2026)
    await seed_voteables_from_snapshot(session, "music", 2026)
    wl = await load_whitelist_db(session, "character", 2026)
    music = await load_whitelist_db(session, "music", 2026)
    total = len(wl.entries) + len(music.entries)
    a, b = sorted(wl.ids)[:2]
    session.add(RawCharacterSubmit(
        vote_year=2026, vote_id="v", attempt=1,
        created_at=datetime(2026, 1, 2, tzinfo=timezone.utc),
        payload=[{"id": a}, {"id": b}], user_ip="",
    ))
    await session.commit()
    dao = ComputeDAO(session)
    compute = ComputeService(dao, fake_redis, settings)
    admin = AdminService(compute, dao)
    await compute.compute_all(2026)
    assert await admin.finalize_ranking(2026) == total
    characters = select(FinalRanking).where(
        FinalRanking.category == "character"
    ).order_by(FinalRanking.rank)
    entries = (await session.scalars(characters)).all()
    assert [e.rank for e in entries] == list(range(1, len(wl.entries) + 1))
    assert [e.display_rank for e in entries[:2]] == [1, 1]
    assert {e.display_rank for e in entries[2:]} == {3}
    assert all(e.vote_percentage == 0.0 == e.first_vote_percentage for e in entries[2:])
    assert {e.voteable_id for e in entries[:2]} == {wl.get(a).voteable_id, wl.get(b).voteable_id}

    # Re-finalizing a different order must not collide with old unique ranks.
    session.add(RawCharacterSubmit(
        vote_year=2026, vote_id="v", attempt=2,
        created_at=datetime(2026, 1, 3, tzinfo=timezone.utc),
        payload=[{"id": a}, {"id": b, "first": True}], user_ip="",
    ))
    for voter in ("second", "third"):
        session.add(RawCharacterSubmit(
            vote_year=2026, vote_id=voter, attempt=1,
            created_at=datetime(2026, 1, 3, tzinfo=timezone.utc),
            payload=[{"id": b}], user_ip="",
        ))
    await session.commit()
    await compute.compute_all(2026)
    # An edit after counting must not remove a zero-vote participant from this archive.
    from src.db_model.candidate import CandidateCharacter
    zero = next(item for item in wl.entries if str(item.candidate_id) not in (a, b))
    await session.delete(await session.get(CandidateCharacter, zero.candidate_id))
    await session.commit()
    from src.apps.result.compute_dao import RankingAlreadyFinalized
    with pytest.raises(RankingAlreadyFinalized):
        await admin.finalize_ranking(2026)
    assert await admin.finalize_ranking(2026, overwrite=True) == total
    entries = (await session.scalars(characters)).all()
    assert entries[0].voteable_id == wl.get(b).voteable_id
    assert len(entries) == len(wl.entries)
    assert entries[0].vote_percentage == 1.0
    assert entries[0].first_vote_percentage == entries[1].vote_percentage == 1 / 3
    assert zero.voteable_id in {e.voteable_id for e in entries[2:]}


@pytest.mark.asyncio
async def test_archive_legacy_entries_resolves_known_id_and_keeps_unknown_nullable(session):
    from sqlalchemy import select
    from src.db_model.candidate import FinalRanking

    await seed_voteables_from_snapshot(session, "music", 2026)
    wl = await load_whitelist_db(session, "music", 2026)
    meta = wl.entries[0]
    entries = [
        {"name": meta.name, "id": meta.old_id, "rank": [{"rank": 1, "vote_count": 3}]},
        {"name": "legacy-unknown", "rank": [{"rank": 2, "vote_count": 2}]},
    ]
    assert await ComputeDAO(session).save_final_ranking(2026, "music", entries, 3, []) == 2
    rows = (await session.execute(
        select(FinalRanking).order_by(FinalRanking.rank)
    )).scalars().all()
    assert rows[0].voteable_id == meta.voteable_id
    assert rows[1].voteable_id is None


@pytest.mark.asyncio
@pytest.mark.parametrize("only_department", ["character", "music"])
async def test_compute_rejects_partial_candidates(
    session, fake_redis, settings, only_department,
):
    # Empty whitelist makes the normal compute pipeline fail before publishing.
    from src.common.exceptions import AppException

    await seed_voteables_from_snapshot(session, only_department, 2026)
    with pytest.raises(AppException, match="WHITELIST_EMPTY"):
        await ComputeService(ComputeDAO(session), fake_redis, settings).compute_all(2026)
    assert not await fake_redis.exists("compute_lock:2026", "result:2026:global_stats")


@pytest.mark.asyncio
async def test_historical_compute_rejected_before_redis(session, fake_redis, settings):
    from src.common.exceptions import AppException

    with pytest.raises(AppException, match="VOTE_YEAR_WINDOW_UNAVAILABLE"):
        await ComputeService(ComputeDAO(session), fake_redis, settings).compute_all(11)
    assert await fake_redis.dbsize() == 0


@pytest.mark.asyncio
async def test_compute_does_not_release_replacement_lease(
    session, fake_redis, settings, monkeypatch,
):
    dao = ComputeDAO(session)

    async def read_after_lease_expired(vote_year, *, cutoff_at):
        # Model a normal lease expiry and acquisition by the next compute task.
        await fake_redis.pexpire("compute_lock:2026", 0)
        assert await fake_redis.set("compute_lock:2026", "next-task", nx=True)
        raise RuntimeError("old task stopped")

    monkeypatch.setattr(dao, "load_char_votes", read_after_lease_expired)
    with pytest.raises(RuntimeError, match="old task stopped"):
        await ComputeService(dao, fake_redis, settings).compute_all(2026)
    assert await fake_redis.get("compute_lock:2026") == "next-task"
