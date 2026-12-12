"""Integration tests for the admin security-monitoring API (B-049)."""
import os

import pytest
import pytest_asyncio
from httpx import AsyncClient, ASGITransport  # noqa: F401 (used by later B-049 tasks)
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from src.db_model.base import Base


@pytest_asyncio.fixture
async def engine():
    eng = create_async_engine("sqlite+aiosqlite:///:memory:", future=True)
    async with eng.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    yield eng
    await eng.dispose()


@pytest_asyncio.fixture
async def db_session(engine) -> AsyncSession:
    maker = async_sessionmaker(bind=engine, class_=AsyncSession, expire_on_commit=False)
    async with maker() as s:
        yield s


@pytest_asyncio.fixture
async def app(engine):
    from src.common.database import get_db_session
    from src.apps.admin.monitor.router import get_redis
    from src.main import create_app

    maker = async_sessionmaker(bind=engine, class_=AsyncSession, expire_on_commit=False)

    async def _override_get_db():
        async with maker() as s:
            yield s

    async def _override_get_redis():
        import fakeredis
        return fakeredis.aioredis.FakeRedis(decode_responses=True)

    a = create_app()
    a.dependency_overrides[get_db_session] = _override_get_db
    a.dependency_overrides[get_redis] = _override_get_redis
    yield a


@pytest.fixture
def admin_secret():
    secret = os.environ.get("ADMIN_SECRET", "test-admin-secret")
    os.environ["ADMIN_SECRET"] = secret
    import src.common.config as cfg
    cfg._settings_instance = None
    yield secret
    cfg._settings_instance = None


async def _seed_char(session, vote_id, user_ip, device=None, fill=None, env=None):
    from src.db_model.raw_submit import RawCharacterSubmit
    session.add(RawCharacterSubmit(
        vote_year=2026, vote_id=vote_id, user_ip=user_ip, additional_fingreprint=device,
        fill_duration_ms=fill, client_env=env, payload=[1, 2], attempt=1,
    ))
    await session.commit()


@pytest.mark.asyncio
async def test_category_totals_and_ip_groups(db_session):
    from src.apps.admin.monitor.dao import MonitorDAO
    # two accounts share one IP, a third is alone
    await _seed_char(db_session, "u1", "1.1.1.1")
    await _seed_char(db_session, "u2", "1.1.1.1")
    await _seed_char(db_session, "u3", "2.2.2.2")

    dao = MonitorDAO(db_session)
    totals = await dao.category_totals()
    assert totals["character"] == 3

    groups = await dao.ip_groups(min_size=2, limit=10)
    assert groups == [{"key": "1.1.1.1", "voter_count": 2}]

    members = await dao.group_members("ip", "1.1.1.1")
    assert sorted(members) == ["u1", "u2"]


@pytest.mark.asyncio
async def test_list_votes_filters_and_pagination(db_session):
    from src.apps.admin.monitor.dao import MonitorDAO
    await _seed_char(db_session, "u1", "1.1.1.1", fill=500)
    await _seed_char(db_session, "u2", "9.9.9.9", fill=8000)

    dao = MonitorDAO(db_session)
    rows, total = await dao.list_votes(
        category="character", vote_id=None, user_ip="1.1.1.1",
        device=None, invalidated=None, page=1, page_size=20,
    )
    assert total == 1
    assert rows[0]["vote_id"] == "u1"
    assert rows[0]["fill_duration_ms"] == 500


@pytest.mark.asyncio
async def test_max_ip_group_size_is_max_not_union(db_session):
    from src.apps.admin.monitor.dao import MonitorDAO
    # IP group A = {u1, u2, u3} on 1.1.1.1 (size 3)
    await _seed_char(db_session, "u1", "1.1.1.1", fill=1500)
    await _seed_char(db_session, "u2", "1.1.1.1")
    await _seed_char(db_session, "u3", "1.1.1.1")
    # IP group B = {u1, u4, u5, u6} on 2.2.2.2 (size 4) -- u1 is in BOTH groups
    await _seed_char(db_session, "u1", "2.2.2.2", fill=900)
    await _seed_char(db_session, "u4", "2.2.2.2")
    await _seed_char(db_session, "u5", "2.2.2.2")
    await _seed_char(db_session, "u6", "2.2.2.2")

    dao = MonitorDAO(db_session)
    features = await dao.account_features("u1")
    # the larger single group (B, size 4), NOT the union of A and B (6)
    assert features.max_ip_group_size == 4
    # happy-path: min_fill_duration_ms reflects the smallest seeded fill for u1
    assert features.min_fill_duration_ms == 900
    # u1 was seeded with no client_env at all
    assert features.has_client_env is False


@pytest.mark.asyncio
async def test_ip_groups_excludes_unknown_sentinel(db_session):
    from src.apps.admin.monitor.dao import MonitorDAO
    await _seed_char(db_session, "u1", "<unknown>")
    await _seed_char(db_session, "u2", "<unknown>")
    await _seed_char(db_session, "u3", "<unknown>")
    await _seed_char(db_session, "u4", "5.5.5.5")
    await _seed_char(db_session, "u5", "5.5.5.5")

    dao = MonitorDAO(db_session)
    groups = await dao.ip_groups(min_size=2, limit=10)
    assert groups == [{"key": "5.5.5.5", "voter_count": 2}]


@pytest.mark.asyncio
async def test_submissions_by_day_buckets(db_session):
    from src.apps.admin.monitor.dao import MonitorDAO
    await _seed_char(db_session, "u1", "1.1.1.1")
    await _seed_char(db_session, "u2", "2.2.2.2")

    dao = MonitorDAO(db_session)
    rows = await dao.submissions_by_day()
    assert sum(r["count"] for r in rows) == 2
    for r in rows:
        assert isinstance(r["date"], str)
        assert len(r["date"]) == 10  # YYYY-MM-DD, not a bare year


@pytest.mark.asyncio
async def test_candidate_vote_ids_selects_suspicious(db_session):
    from src.apps.admin.monitor.dao import MonitorDAO
    await _seed_char(db_session, "u1", "1.1.1.1", fill=200, env=None)
    await _seed_char(
        db_session, "u2", "2.2.2.2", fill=9000, env={"ua": "Mozilla/5.0"}
    )

    dao = MonitorDAO(db_session)
    candidates = await dao.candidate_vote_ids(
        cluster_min=5, fast_fill_ms=2000, cap=100
    )
    assert "u1" in candidates
    assert "u2" not in candidates


@pytest.mark.asyncio
async def test_distinct_ip_and_device_counts(db_session):
    from src.apps.admin.monitor.dao import MonitorDAO
    await _seed_char(db_session, "u1", "1.1.1.1", device="dev-a")
    await _seed_char(db_session, "u2", "1.1.1.1", device="dev-a")
    await _seed_char(db_session, "u3", "2.2.2.2", device="dev-b")

    dao = MonitorDAO(db_session)
    assert await dao.distinct_ip_count() == 2
    assert await dao.distinct_device_count() == 2


@pytest.mark.asyncio
async def test_service_suspects_ranks_fast_fill(db_session):
    import fakeredis
    from src.apps.admin.monitor.service import MonitorService
    from src.common.config import get_settings

    await _seed_char(db_session, "bot", "3.3.3.3", fill=200, env=None)   # suspicious
    await _seed_char(db_session, "human", "4.4.4.4", fill=9000,
                     env={"ua": "Mozilla/5.0"})                          # clean

    redis = fakeredis.aioredis.FakeRedis(decode_responses=True)
    svc = MonitorService(db_session, redis, get_settings())
    page = await svc.suspects(page=1, page_size=20)
    ids = [s.vote_id for s in page.items]
    assert "bot" in ids
    top = page.items[0]
    assert top.vote_id == "bot"
    assert top.score >= 3
    assert top.reasons


@pytest.mark.asyncio
async def test_overview_endpoint_requires_secret(app):
    async with AsyncClient(transport=ASGITransport(app=app),
                           base_url="http://test") as ac:
        resp = await ac.get("/api/v1/admin/monitor/overview")   # no header
    assert resp.status_code == 403


@pytest.mark.asyncio
async def test_overview_endpoint_returns_totals(app, db_session, admin_secret):
    await _seed_char(db_session, "u1", "1.1.1.1")
    await _seed_char(db_session, "u2", "1.1.1.1")
    async with AsyncClient(transport=ASGITransport(app=app),
                           base_url="http://test") as ac:
        resp = await ac.get("/api/v1/admin/monitor/overview",
                            headers={"X-Admin-Secret": admin_secret})
    assert resp.status_code == 200
    body = resp.json()
    assert body["category_totals"]["character"] == 2
    assert body["distinct_ips"] == 1


@pytest.mark.asyncio
async def test_votes_endpoint_filter(app, db_session, admin_secret):
    await _seed_char(db_session, "u1", "1.1.1.1", fill=500)
    await _seed_char(db_session, "u2", "9.9.9.9")
    async with AsyncClient(transport=ASGITransport(app=app),
                           base_url="http://test") as ac:
        resp = await ac.get(
            "/api/v1/admin/monitor/votes?category=character&user_ip=1.1.1.1",
            headers={"X-Admin-Secret": admin_secret},
        )
    assert resp.status_code == 200
    body = resp.json()
    assert body["total"] == 1
    assert body["items"][0]["vote_id"] == "u1"


@pytest.mark.asyncio
async def test_votes_endpoint_rejects_bad_category(app, admin_secret):
    async with AsyncClient(transport=ASGITransport(app=app),
                           base_url="http://test") as ac:
        resp = await ac.get(
            "/api/v1/admin/monitor/votes?category=bogus",
            headers={"X-Admin-Secret": admin_secret},
        )
    assert resp.status_code == 422


@pytest.mark.asyncio
async def test_invalidate_and_restore_vote(app, db_session, admin_secret):
    from src.db_model.raw_submit import RawCharacterSubmit
    row = RawCharacterSubmit(
        vote_year=2026, vote_id="u1", user_ip="1.1.1.1", payload=[1], attempt=1,
    )
    db_session.add(row)
    await db_session.commit()
    await db_session.refresh(row)
    rid = row.id

    async with AsyncClient(transport=ASGITransport(app=app),
                           base_url="http://test") as ac:
        h = {"X-Admin-Secret": admin_secret}
        r1 = await ac.patch(
            f"/api/v1/admin/monitor/vote/character/{rid}/invalidate", headers=h)
        assert r1.status_code == 200 and r1.json()["ok"] is True
        # verify flag via the votes listing
        r2 = await ac.get(
            "/api/v1/admin/monitor/votes?category=character&invalidated=true",
            headers=h)
        assert r2.json()["total"] == 1
        r3 = await ac.patch(
            f"/api/v1/admin/monitor/vote/character/{rid}/restore", headers=h)
        assert r3.status_code == 200
        r4 = await ac.get(
            "/api/v1/admin/monitor/votes?category=character&invalidated=true",
            headers=h)
        assert r4.json()["total"] == 0


@pytest.mark.asyncio
async def test_invalidate_unknown_row_404(app, admin_secret):
    async with AsyncClient(transport=ASGITransport(app=app),
                           base_url="http://test") as ac:
        r = await ac.patch(
            "/api/v1/admin/monitor/vote/character/999999/invalidate",
            headers={"X-Admin-Secret": admin_secret})
    assert r.status_code == 404


@pytest.mark.asyncio
async def test_review_upsert(app, db_session, admin_secret):
    async with AsyncClient(transport=ASGITransport(app=app),
                           base_url="http://test") as ac:
        h = {"X-Admin-Secret": admin_secret}
        r = await ac.patch(
            "/api/v1/admin/monitor/account/u1/review",
            headers=h, json={"status": "suspicious", "note": "shared IP"})
        assert r.status_code == 200 and r.json()["ok"] is True
        # second upsert overwrites, still one row, reflected in account detail
        await ac.patch(
            "/api/v1/admin/monitor/account/u1/review",
            headers=h, json={"status": "cleared", "note": ""})
        detail = await ac.get(
            "/api/v1/admin/monitor/account/u1", headers=h)
    assert detail.json()["review"]["status"] == "cleared"


@pytest.mark.asyncio
async def test_monitor_aggregates_signals_across_categories(db_session):
    from datetime import UTC, datetime, timedelta

    from src.apps.admin.monitor.dao import MonitorDAO
    from src.apps.admin.monitor.scoring import score_account
    from src.db_model.raw_submit import RawCharacterSubmit, RawMusicSubmit
    from src.db_model.user import User

    now = datetime(2026, 7, 1, tzinfo=UTC)
    db_session.add_all([
        User(id="recent", register_date=now - timedelta(seconds=1)),
        User(id="no-votes", register_date=now),
    ])

    def row(model, vid, env, **kwargs):
        return model(
            vote_year=2026, vote_id=vid, user_ip="<unknown>",
            client_env=env, fill_duration_ms=9000, created_at=now,
            payload=[1], **kwargs,
        )

    db_session.add_all([
        row(RawCharacterSubmit, "recent", {"ua": "Browser"}),
        row(RawMusicSubmit, "scripted", {"ua": "Headless test"}),
        row(RawMusicSubmit, "no-env", {"lang": "en"}),
        row(RawCharacterSubmit, "mixed", {}),
        row(RawMusicSubmit, "mixed", {"ua": "Browser"}),
        row(RawCharacterSubmit, "empty-ua", {"ua": ""}),
        row(RawMusicSubmit, "null-ua", {"ua": None}),
    ])
    await db_session.commit()

    dao = MonitorDAO(db_session, vote_year=2026)
    candidates = await dao.candidate_features(5, 2000)
    assert [vid for vid, _ in candidates] == [
        "empty-ua", "no-env", "null-ua", "recent", "scripted",
    ]
    for vid, features in candidates:
        assert features == await dao.account_features(vid)
        assert score_account(features).score > 0


@pytest.mark.asyncio
async def test_suspect_pagination_includes_accounts_beyond_old_cap(db_session):
    import fakeredis

    from src.apps.admin.monitor.service import MonitorService
    from src.common.config import get_settings
    from src.db_model.raw_submit import RawCharacterSubmit, RawMusicSubmit

    # A later category must remain reachable even if the first category is large.
    db_session.add_all([
        RawCharacterSubmit(
            vote_year=2026, vote_id=f"a{i:04d}", user_ip="<unknown>",
            client_env=None, payload=[1],
        )
        for i in range(2001)
    ])
    db_session.add(RawMusicSubmit(
        vote_year=2026, vote_id="z", user_ip="<unknown>",
        client_env=None, payload=[1],
    ))
    await db_session.commit()
    redis = fakeredis.aioredis.FakeRedis(decode_responses=True)
    try:
        svc = MonitorService(db_session, redis, get_settings())
        first = await svc.suspects(page=1, page_size=200)
        final = await svc.suspects(page=11, page_size=200)
        assert first.total == final.total == 2002
        assert not first.truncated and not final.truncated
        assert [item.vote_id for item in first.items] == [
            f"a{i:04d}" for i in range(200)
        ]
        assert [item.vote_id for item in final.items] == ["a2000", "z"]
    finally:
        await redis.aclose()


@pytest.mark.asyncio
async def test_cross_stage_account_timeline_and_prefix_groups(app, db_session, admin_secret):
    from datetime import UTC, datetime, timedelta
    from urllib.parse import quote

    from src.common.crypto import ip_blind_index, ip_prefix
    from src.db_model import PaperAnswer, SecurityEvent, User

    registration = "2001:db8:1:2::99"
    db_session.add(User(
        id="u1", register_device_id="dev-1", register_ip_prefix=ip_prefix(registration),
        register_ip_idx=ip_blind_index(registration),
    ))
    db_session.add(User(id="u2"))
    for group in (10, 20, 30):
        db_session.add(PaperAnswer(
            vote_id="u1", vote_year=2026, questionnaire_id=1, group_id=group, attempt=1,
        ))
    now = datetime.now(UTC)

    def add(i, kind, outcome, ip, *, user="u1", year=2026, attempt=None, reason=None):
        db_session.add(SecurityEvent(
            id=str(i), user_id=user, source="graphql", vote_year=year, event_type=kind,
            occurred_at=now + timedelta(seconds=i), outcome=outcome, reason_code=reason,
            device_id="dev-1", ip_idx=ip_blind_index(ip), ip_prefix=ip_prefix(ip),
            business_attempt=attempt, fill_duration_ms=i * 100, client_env={"ua": "Browser"},
        ))

    add(1, "auth_login", "accepted", registration, year=None)
    add(2, "questionnaire_submit", "accepted", registration, attempt=1)
    add(3, "questionnaire_submit", "idempotent_noop", "2001:db8:1:2::5", attempt=1)
    add(4, "vote_music", "accepted", registration, attempt=1)
    add(5, "vote_cp", "rejected", "192.0.2.1", reason="INVALID_CANDIDATE")
    add(6, "questionnaire_submit", "failed", None, reason="INTERNAL_ERROR")
    add(7, "vote_cp", "accepted", "192.0.2.1", year=2025)
    add(8, "vote_cp", "accepted", "192.0.2.4", user="u2")
    add(9, "vote_cp", "accepted", "2001:db8:1:2::8", user="u2")
    await db_session.commit()

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test",
                           headers={"X-Admin-Secret": admin_secret}) as ac:
        base = "/api/v1/admin/monitor"
        overview = (await ac.get(f"{base}/overview")).json()
        assert overview["questionnaire_participants"] == 1
        assert overview["questionnaire_events"] == {
            "accepted": 1, "idempotent_noop": 1, "failed": 1, "rejected": 0,
        }
        groups = (await ac.get(f"{base}/groups?kind=ip_prefix")).json()["items"]
        assert {g["key"]: g["voter_count"] for g in groups} == {
            "192.0.2.0/24": 2, "2001:db8:1:2::/64": 2,
        }
        for group in groups:
            key = quote(group["key"], safe="")
            assert (await ac.get(f"{base}/groups/ip_prefix/{key}/members")).json() == ["u1", "u2"]

        response = await ac.get(f"{base}/account/u1?event_page_size=3")
        assert response.status_code == 200
        assert registration not in response.text and "ip_idx" not in response.text
        detail = response.json()
        assert detail["register_device_id"] == "dev-1"
        assert detail["register_to_vote_ip_match"] is True
        assert detail["register_to_questionnaire_ip_match"] is True
        assert detail["event_total"] == 6
        assert detail["failed_count"] == detail["rejected_count"] == 1
        assert detail["questionnaire_batch_total"] == 1
        assert detail["questionnaire_batches"][0]["answer_count"] == 3
        events = detail["security_events"]
        assert [e["outcome"] for e in events] == ["failed", "rejected", "accepted"]
        assert events[1]["reason_code"] == "INVALID_CANDIDATE"
        assert events[1]["ip_relation"] == "different_prefix"
        second = (await ac.get(f"{base}/account/u1?event_page_size=3&event_page=2")).json()
        assert [e["ip_relation"] for e in second["security_events"]] == [
            "same_prefix", "same_ip", "same_ip",
        ]
        assert second["security_events"][0]["outcome"] == "idempotent_noop"
        assert second["security_events"][-1]["event_type"] == "auth_login"
        unknown = (await ac.get(f"{base}/account/u2")).json()
        assert unknown["register_ip_prefix"] is None
        assert unknown["register_to_vote_ip_match"] is None
        assert unknown["security_events"][0]["ip_relation"] == "unknown"


@pytest.mark.asyncio
async def test_questionnaire_and_rejection_signals_without_raw_ballots(db_session):
    from src.apps.admin.monitor.dao import MonitorDAO
    from src.apps.admin.monitor.scoring import REJECTION_MIN_COUNT, score_account
    from src.common.security_event import Operation

    for uid, ms, ua in (("fast", 200, "Browser"), ("script", 8000, "httpx"),
                        ("missing", 8000, None), ("clean", 8000, "Browser")):
        Operation("questionnaire_submit", user_id=uid, vote_year=2026,
                  fill_duration_ms=ms, client_env={"ua": ua} if ua else None).record_in_tx(db_session)
    Operation("questionnaire_submit", user_id="clean", vote_year=2026, fill_duration_ms=1,
              client_env={"ua": "Browser"}).record_in_tx(db_session, "idempotent_noop")
    for _ in range(REJECTION_MIN_COUNT):
        Operation("vote_cp", user_id="attempts", vote_year=2026).record_in_tx(
            db_session, "rejected", reason_code="INVALID_CANDIDATE",
        )
        Operation("vote_cp", user_id="outage", vote_year=2026).record_in_tx(
            db_session, "failed", reason_code="INTERNAL_ERROR",
        )
    await db_session.commit()
    dao = MonitorDAO(db_session, 2026)
    candidates = dict(await dao.candidate_features(5, 2000))
    assert set(candidates) == {"fast", "script", "missing", "attempts"}
    assert candidates["attempts"].recent_rejections == REJECTION_MIN_COUNT
    for uid in ("fast", "script", "missing"):
        reasons = score_account(candidates[uid]).reasons
        assert len(reasons) == 1 and "问卷" in reasons[0]
    assert score_account(await dao.account_features("clean")).score == 0
