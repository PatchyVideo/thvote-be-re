"""Integration tests: ComputeDAO.load_*_votes reading raw_* submission tables.

B-050 Task 2: load_char_votes/load_music_votes/load_cp_votes must read the
real submission tables (raw_character/raw_music/raw_cp) instead of the dead
path-B tables (character/music/cp): take the latest submission per vote_id,
exclude invalidated rows, and normalize the JSON payload.
"""
from __future__ import annotations

import os
from datetime import datetime, timedelta, timezone

import pytest
import pytest_asyncio
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from src.apps.result.compute_dao import ComputeDAO
from src.db_model.base import Base
from src.db_model.questionnaire_def import (
    OptionDef,
    PaperAnswer,
    QuestionDef,
    QuestionnaireDef,
    QuestionGroupDef,
)
from src.db_model.raw_submit import RawCharacterSubmit


@pytest.mark.asyncio
async def test_questionnaire_completion_latest_batch_and_visible_groups(session):
    session.add_all([
        QuestionnaireDef(id=1, key="main", title="主问卷"),
        QuestionnaireDef(id=2, key="extra", title="选填问卷"),
        QuestionnaireDef(id=3, key="unconfigured", title="未配题问卷"),
        QuestionGroupDef(id=10, questionnaire_id=1, order=1),
        QuestionGroupDef(id=11, questionnaire_id=1, order=2, hidden_by_default=True),
        QuestionGroupDef(id=20, questionnaire_id=2, order=1),
        QuestionDef(id=100, group_id=10, type="Single"),
        QuestionDef(id=110, group_id=11, type="Single"),
        QuestionDef(id=200, group_id=20, type="Input"),
        OptionDef(id=1000, question_id=100, related_question_ids=[110]),
        OptionDef(id=1001, question_id=100),
        OptionDef(id=1100, question_id=110),
    ])

    def answer(user, attempt, qn, group, question, options=None, text=None, year=12):
        return PaperAnswer(
            vote_id=user, vote_year=year, attempt=attempt,
            questionnaire_id=qn, group_id=group, active_question_id=question,
            selected_option_ids=options or [], input_text=text,
        )

    session.add_all([
        answer("u1", 1, 1, 10, 100, [1000]),
        answer("u1", 1, 1, 11, 110, [1100]),
        answer("u1", 1, 2, 20, 200, text="旧批次填完"),
        # New batch omits the triggered group and extra questionnaire.
        answer("u1", 2, 1, 10, 100, [1000]),
        # Hidden group is not required when its option wasn't selected.
        answer("u2", 1, 1, 10, 100, [1001]),
        answer("u2", 1, 2, 20, 200, text="  "),
        answer("u3", 1, 1, 10, 100, [1001], year=11),
        answer("u4", 1, 2, 20, 200, text="填写完成"),
    ])
    await session.commit()
    # No semantic codes are configured: completion still uses real structure.
    assert await ComputeDAO(session).load_questionnaire_completion(12) == {
        "main": {"u2"}, "extra": {"u4"}, "unconfigured": set(),
    }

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


@pytest.mark.asyncio
async def test_load_char_votes_latest_only_and_excludes_invalidated(session):
    base = datetime(2026, 1, 1, tzinfo=timezone.utc)
    session.add_all([
        # voteA 旧提交
        RawCharacterSubmit(vote_year=2026, vote_id="voteA", attempt=1, created_at=base,
                           user_ip="x", payload=[{"id": "aaaa1111", "first": False}]),
        # voteA 新提交（同 vote_id，更晚）→ 应只取这条
        RawCharacterSubmit(vote_year=2026, vote_id="voteA", attempt=2,
                           created_at=base + timedelta(hours=1),
                           user_ip="x", payload=[{"id": "bbbb2222", "first": True}]),
        # voteB 被作废 → 应排除
        RawCharacterSubmit(vote_year=2026, vote_id="voteB", attempt=1, created_at=base,
                           user_ip="x", invalidated=True,
                           payload=[{"id": "aaaa1111", "first": False}]),
        # voteC legacy list[str] payload → 归一化
        RawCharacterSubmit(vote_year=2026, vote_id="voteC", attempt=1, created_at=base,
                           user_ip="x", payload=["aaaa1111"]),
    ])
    await session.commit()

    dao = ComputeDAO(session)
    votes = await dao.load_char_votes(2026)
    by_vote = {vid: items for vid, _, items in votes}

    assert "voteB" not in by_vote  # invalidated 排除
    assert by_vote["voteA"] == [{"id": "bbbb2222", "first": True}]  # 只取最新
    # voteC: legacy list[str] 已归一化
    assert by_vote["voteC"] == [{"id": "aaaa1111", "first": False, "reason": None}]


@pytest.mark.asyncio
async def test_invalidated_latest_row_drops_vote_no_fallback(session):
    """legacy 选民多行:最新行被作废 → 整个 vote_id 丢弃,不回退到更旧的合法行。"""
    base = datetime(2026, 1, 1, tzinfo=timezone.utc)
    session.add_all([
        RawCharacterSubmit(vote_year=2026, vote_id="legacy", attempt=1, created_at=base,
                           user_ip="x", payload=[{"id": "old_id", "first": False}]),
        RawCharacterSubmit(vote_year=2026, vote_id="legacy", attempt=2,
                           created_at=base + timedelta(hours=1),
                           user_ip="x", invalidated=True,
                           payload=[{"id": "new_id", "first": False}]),
    ])
    await session.commit()
    dao = ComputeDAO(session)
    votes = await dao.load_char_votes(2026)
    # 最新行作废 → 整票丢弃,不回退到 old_id
    assert all(vid != "legacy" for vid, _, _ in votes)


@pytest.mark.asyncio
async def test_char_history_returns_all_rows_excluding_invalidated_voter(session):
    """load_char_history 返回全部提交行(非仅最新),选民排除口径与
    _latest_per_vote 完全一致:v1 两次有效提交全部保留;v2 唯一一次提交的
    (也是最新)行被作废 → 整个 vote_id 出局。"""
    base = datetime(2026, 1, 1, tzinfo=timezone.utc)
    session.add_all([
        RawCharacterSubmit(vote_year=2026, vote_id="v1", attempt=1, created_at=base,
                           user_ip="x", payload=[{"id": "aaaa1111", "first": False}]),
        RawCharacterSubmit(vote_year=2026, vote_id="v1", attempt=2,
                           created_at=base + timedelta(hours=1),
                           user_ip="x", payload=[{"id": "bbbb2222", "first": True}]),
        RawCharacterSubmit(vote_year=2026, vote_id="v2", attempt=1, created_at=base,
                           user_ip="x", invalidated=True,
                           payload=[{"id": "cccc3333", "first": False}]),
    ])
    await session.commit()

    dao = ComputeDAO(session)
    hist = await dao.load_char_history(2026)
    ids = {(vid, att) for vid, _, att, _ in hist}
    assert ids == {("v1", 1), ("v1", 2)}  # v2 整体出局(与 _latest_per_vote 同口径)


@pytest.mark.asyncio
async def test_questionnaire_votes_carry_row_timestamp(session):
    """问卷数据加载时每项应携带 created_at 时间戳用于趋势数据分组。"""
    base = datetime(2026, 1, 1, 12, 0, 0, tzinfo=timezone.utc)
    vote_year = 12

    # 创建问卷定义
    qdef = QuestionnaireDef(key="test_q", title="Test Questionnaire")
    session.add(qdef)
    await session.flush()

    qgroup_id = 1
    qid = 1
    oid = 1

    # 创建题目与选项(均带 code)
    qdef_row = QuestionDef(
        id=qid, group_id=qgroup_id, code="Q0001",
        content="Test Question", type="Single"
    )
    option_row = OptionDef(
        id=oid, question_id=qid, code="O0001", content="Option A"
    )
    session.add_all([qdef_row, option_row])
    await session.flush()

    # 创建问卷回答(来自两个不同投票者,不同时间)
    pa1 = PaperAnswer(
        vote_id="voter1", vote_year=vote_year,
        questionnaire_id=qdef.id, group_id=qgroup_id,
        active_question_id=qid,
        selected_option_ids=[oid],
        input_text=None,
        created_at=base
    )
    pa2 = PaperAnswer(
        vote_id="voter2", vote_year=vote_year,
        questionnaire_id=qdef.id, group_id=qgroup_id,
        active_question_id=qid,
        selected_option_ids=[oid],
        input_text=None,
        created_at=base + timedelta(hours=1)
    )
    session.add_all([pa1, pa2])
    await session.commit()

    # 加载问卷投票数据
    dao = ComputeDAO(session)
    votes = await dao.load_questionnaire_votes(vote_year=vote_year)

    # 验证返回格式: list[tuple[str, list[dict]]]
    assert len(votes) == 2
    for vote_id, items in votes:
        assert isinstance(vote_id, str)
        assert isinstance(items, list)
        # 每项应包含 ts 字段,值为 datetime 类型
        assert all(isinstance(i, dict) for i in items)
        assert all("ts" in i for i in items)
        assert all(isinstance(i["ts"], datetime) for i in items)


@pytest.mark.asyncio
async def test_compute_dao_excludes_removed_users_across_votes_and_questionnaires(
    session,
):
    """S-1: soft-deleted/banned users must be excluded from all tally reads,
    while legacy/mock votes without a User row remain included and unbanning
    restores eligibility on recompute."""
    from src.apps.user.dao import UserDAO
    from src.db_model.raw_submit import RawCPSubmit, RawMusicSubmit
    from src.db_model.user import User

    base = datetime(2026, 6, 1, tzinfo=timezone.utc)
    vote_year = 12
    session.add_all([
        User(id="active-u", removed=False),
        User(id="removed-u", removed=True),
        QuestionnaireDef(id=1, key="main", title="主问卷"),
        QuestionGroupDef(id=10, questionnaire_id=1, order=1),
        QuestionDef(id=100, group_id=10, code="q_gender", type="Single"),
        OptionDef(id=1000, question_id=100, code="opt_a"),
    ])
    for vid in ("active-u", "removed-u", "mock-no-user-row"):
        session.add_all([
            RawCharacterSubmit(
                vote_year=vote_year, vote_id=vid, attempt=1,
                created_at=base, user_ip="1.1.1.1",
                payload=[{"id": "1", "first": True}],
            ),
            RawMusicSubmit(
                vote_year=vote_year, vote_id=vid, attempt=1,
                created_at=base, user_ip="1.1.1.1",
                payload=[{"id": "10", "first": False}],
            ),
            RawCPSubmit(
                vote_year=vote_year, vote_id=vid, attempt=1,
                created_at=base, user_ip="1.1.1.1",
                payload=[{"id_a": "1", "id_b": "2", "first": False}],
            ),
            PaperAnswer(
                vote_id=vid, vote_year=vote_year, attempt=1,
                questionnaire_id=1, group_id=10, active_question_id=100,
                selected_option_ids=[1000], created_at=base,
            ),
        ])
    await session.commit()

    dao = ComputeDAO(session)
    expected = {"active-u", "mock-no-user-row"}

    assert {vid for vid, _, _ in await dao.load_char_votes(vote_year)} == expected
    assert {vid for vid, _, _ in await dao.load_music_votes(vote_year)} == expected
    assert {vid for vid, _, _ in await dao.load_cp_votes(vote_year)} == expected
    assert {vid for vid, _, _, _ in await dao.load_char_history(vote_year)} == expected
    assert {vid for vid, _, _, _ in await dao.load_music_history(vote_year)} == expected
    assert {vid for vid, _, _, _ in await dao.load_cp_history(vote_year)} == expected
    assert {vid for vid, _ in await dao.load_questionnaire_votes(vote_year)} == expected
    assert (await dao.load_questionnaire_completion(vote_year))["main"] == expected
    assert {
        vid for vid, _, _, _ in await dao.load_questionnaire_history(vote_year)
    } == expected

    # Unban restores the account's votes on next read
    await UserDAO(session).set_removed("removed-u", removed=False)
    expected_after_unban = expected | {"removed-u"}
    char_votes = await dao.load_char_votes(vote_year)
    assert {vid for vid, _, _ in char_votes} == expected_after_unban
    assert (
        await dao.load_questionnaire_completion(vote_year)
    )["main"] == expected_after_unban


@pytest.mark.asyncio
async def test_latest_per_vote_prefers_higher_attempt_over_future_created_at(session):
    """H-7: even if an older attempt has a skewed/future created_at, a newer
    server-assigned attempt must win in both ComputeDAO and SubmitDAO."""
    from src.apps.submit.dao import SubmitDAO

    future = datetime(2099, 1, 1, tzinfo=timezone.utc)
    now = datetime(2026, 6, 1, tzinfo=timezone.utc)
    session.add_all([
        RawCharacterSubmit(
            vote_year=2026, vote_id="v-skew", attempt=1,
            created_at=future, user_ip="1.1.1.1",
            payload=[{"id": "forged_first", "first": True}],
        ),
        RawCharacterSubmit(
            vote_year=2026, vote_id="v-skew", attempt=2,
            created_at=now, user_ip="1.1.1.1",
            payload=[{"id": "real_second", "first": True}],
        ),
    ])
    await session.commit()

    rows = await ComputeDAO(session).load_char_votes(2026)
    votes = {vid: items for vid, _, items in rows}
    assert votes["v-skew"] == [{"id": "real_second", "first": True}]

    latest = await SubmitDAO(session).get_character_submit("v-skew")
    assert latest is not None
    assert latest["attempt"] == 2
    assert latest["payload"] == [{"id": "real_second", "first": True}]


@pytest.mark.asyncio
async def test_cutoff_applies_before_latest_selection_and_to_all_histories(session):
    from src.db_model.raw_submit import RawCPSubmit, RawMusicSubmit

    cutoff = datetime(2026, 6, 1, tzinfo=timezone.utc)
    session.add_all([
        QuestionnaireDef(id=1, key="main", title="主问卷"),
        QuestionGroupDef(id=10, questionnaire_id=1, order=1),
        QuestionDef(id=100, group_id=10, code="100", type="Single"),
        OptionDef(id=1000, question_id=100, code="1000"),
    ])
    for model in (RawCharacterSubmit, RawMusicSubmit, RawCPSubmit):
        session.add_all([
            model(vote_year=12, vote_id="v", attempt=1, created_at=cutoff,
                  user_ip="", payload=[{"id": "before"}]),
            model(vote_year=12, vote_id="v", attempt=2,
                  created_at=cutoff + timedelta(seconds=1),
                  user_ip="", payload=[{"id": "after"}]),
        ])
    session.add_all([
        PaperAnswer(
            vote_id="v", vote_year=12, attempt=1, created_at=cutoff,
            questionnaire_id=1, group_id=10, active_question_id=100,
            selected_option_ids=[1000],
        ),
        PaperAnswer(
            vote_id="v", vote_year=12, attempt=2,
            created_at=cutoff + timedelta(seconds=1),
            questionnaire_id=1, group_id=10, active_question_id=100,
            selected_option_ids=[],
        ),
    ])
    await session.commit()
    dao = ComputeDAO(session)
    for load_votes, load_history in (
        (dao.load_char_votes, dao.load_char_history),
        (dao.load_music_votes, dao.load_music_history),
        (dao.load_cp_votes, dao.load_cp_history),
    ):
        votes = await load_votes(12, cutoff_at=cutoff)
        assert votes[0][2] == [{"id": "before"}]
        assert [h[2] for h in await load_history(12, cutoff_at=cutoff)] == [1]
    assert dict(await dao.load_questionnaire_votes(12, cutoff_at=cutoff))[
        "v"
    ][0]["answer"] == ["1000"]
    assert await dao.load_questionnaire_completion(12, cutoff_at=cutoff) == {
        "main": {"v"},
    }
    assert [
        h[2] for h in await dao.load_questionnaire_history(12, cutoff_at=cutoff)
    ] == [1]
