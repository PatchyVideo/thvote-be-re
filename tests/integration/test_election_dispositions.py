"""Election-scoped eligibility, atomic administration and snapshot publication."""

import json

import pytest
import pytest_asyncio
from httpx import ASGITransport, AsyncClient
from sqlalchemy import event, func, select, update

from src.apps.admin.disposition import SHARED_ADMIN, set_exclusion
from src.apps.questionnaire.dao import QuestionnaireDAO
from src.apps.result.advanced_search import service as advanced
from src.apps.result.compute_dao import ComputeDAO
from src.apps.result.compute_service import ComputeService
from src.apps.result.eligibility import current_revision
from src.apps.submit.dao import SubmitDAO
from src.apps.user.schemas import LoginEmailPasswordRequest
from src.common.config import get_settings
from src.common.database import get_db_session
from src.common.exceptions import ValidationError
from src.common.redis import get_redis
from src.db_model import (
    AdminAuditLog, CandidateCharacter, CandidateMusic, DojinNomination, FinalRanking,
    OptionDef, PaperAnswer, QuestionDef, RawCharacterSubmit, User, VoteableCharacter,
    VoteableMusic, VoterExclusion,
)
from tests.helpers.users import make_user
from tests.integration.test_questionnaire_submissions import seed

ADMIN = "/api/v1/admin"
MONITOR = ADMIN + "/monitor"


@pytest_asyncio.fixture
async def client(session_maker, patch_redis, monkeypatch):
    from src.main import create_app

    settings = get_settings()
    monkeypatch.setattr(settings, "vote_year", 12)
    monkeypatch.setattr(settings, "admin_secret", "test-admin-secret")
    monkeypatch.setattr(advanced, "get_session_maker", lambda: session_maker)
    app = create_app()

    async def db():
        async with session_maker() as s:
            yield s

    async def redis():
        return patch_redis

    app.dependency_overrides[get_db_session] = db
    app.dependency_overrides[get_redis] = redis
    monkeypatch.setattr("src.apps.submit.router.get_redis_client", redis)
    async with AsyncClient(
        transport=ASGITransport(app=app), base_url="http://test",
        headers={"X-Admin-Secret": settings.admin_secret, "X-Actor-Id": "forged"},
    ) as ac:
        yield ac


@pytest.mark.asyncio
async def test_silent_exclusion_recompute_and_restore(client, session, user_service, patch_redis):
    await make_user(session, user_id="v", email="v@example.com", password="test-password")
    session.add_all([
        User(id="other"), VoteableCharacter(id=1, name="Alice"), VoteableMusic(id=1, name="Song"),
        CandidateCharacter(id=1, vote_year=12, voteable_id=1),
        CandidateMusic(id=1, vote_year=12, voteable_id=1),
        RawCharacterSubmit(vote_id="v", vote_year=11, payload=[{"id": "1"}]),
        RawCharacterSubmit(vote_id="other", vote_year=12, payload=[{"id": "1"}]),
        DojinNomination(id=1, vote_id="v", vote_year=12, slot=1, status="approved",
                        url="https://example.com", dojin_type="MUSIC"),
    ])
    rows = await seed(session)
    await session.execute(update(QuestionDef).where(QuestionDef.id == 100).values(code="100"))
    await session.execute(update(OptionDef).values(code="1000"))
    for year in (11, 12):
        await QuestionnaireDAO(session).replace_answers("v", year, rows)
    dao = ComputeDAO(session)
    compute = ComputeService(dao, patch_redis, get_settings())
    status = MONITOR + "/snapshot-status"
    exclusion = MONITOR + "/account/v/exclusion"
    assert (await client.get(status)).json()["status"] == "unknown"
    await compute.compute_all(12)
    assert (await client.get(status)).json()["status"] == "synced"
    assert (await client.patch(exclusion, json={
        "excluded": True, "reason_code": "manual", "actor_id": "forged",
    })).status_code == 200
    assert (await client.get(status)).json()["status"] == "stale"
    assert (await client.post(ADMIN + "/finalize-ranking")).status_code == 409
    with pytest.raises(ValidationError, match="ADVANCED_SEARCH_BUSY"):
        await advanced.ensure_filtered_results(patch_redis, get_settings(), 12, 'chars: ["Alice"]')

    login = await user_service.login_with_email_password(
        LoginEmailPasswordRequest(email="v@example.com", password="test-password")
    )
    response = await client.post("/api/v1/character/", json={
        "meta": {"vote_token": login.vote_token}, "characters": [{"id": "1"}],
    })
    assert response.status_code == 200, response.text
    assert (await SubmitDAO(session, 12).has_submit("v"))["characters"]
    assert (await SubmitDAO(session, 12).get_statistics())["num_character"] == 1
    assert not await SubmitDAO(session, 12).list_approved_nominations(1, 10, vote_year=12)
    assert [x[0] for x in await dao.load_char_votes(11)] == ["v"]
    assert [x[0] for x in await dao.load_questionnaire_votes(11)] == ["v"]
    assert not await dao.load_questionnaire_history(12)
    assert not any((await dao.load_questionnaire_completion(12)).values())

    await compute.compute_all(12)
    synced = (await client.get(status)).json()
    assert synced["status"] == "synced" and synced["published_revision"] == 1
    assert synced["last_disposition_at"]
    infix = await advanced.ensure_filtered_results(patch_redis, get_settings(), 12, 'chars: ["Alice"]')
    for prefix in ("result:12:", f"result:12:{infix}:"):
        ranking = json.loads(await patch_redis.get(prefix + "chars:ranking"))
        assert ranking[0]["rank"][0]["vote_count"] == 1
        assert sum(point["cnt"] for point in ranking[0]["trend"]) == 1
        assert json.loads(await patch_redis.get(prefix + "global_stats"))["num_finished_paper"] == 0
    assert (await client.patch(exclusion, json={"excluded": False})).status_code == 200
    assert (await client.get(status)).json()["status"] == "stale"
    assert len(await dao.load_char_votes(12)) == 2
    assert len(await dao.load_questionnaire_votes(12)) == 1
    assert len(await SubmitDAO(session, 12).list_approved_nominations(1, 10, vote_year=12)) == 1


@pytest.mark.asyncio
async def test_shared_actor_history_filters_and_revision_scope(client, session):
    session.add(User(id="v"))
    session.add_all(RawCharacterSubmit(id=y, vote_year=y, vote_id="v", payload=[])
                    for y in (10, 11, 12))
    session.add(FinalRanking(vote_year=10, category="music", rank=1, name="archive",
                             vote_count=1, first_vote_count=0))
    session.add(DojinNomination(id=1, vote_year=12, vote_id="v", slot=1,
                                url="https://example.com", dojin_type="MUSIC"))
    session.add_all(PaperAnswer(vote_year=12, vote_id="v", questionnaire_id=1, group_id=i,
                                attempt=1, input_text="private answer") for i in (1, 2))
    await session.commit()
    for year in (11, 12):
        r = await client.patch(MONITOR + "/account/v/review", json={
            "vote_year": year, "status": "checked", "note": str(year), "actor_id": "forged",
        })
        assert r.status_code == 200
    for year in (11, 12):
        detail = (await client.get(MONITOR + f"/account/v?vote_year={year}")).json()
        assert detail["review"]["note"] == str(year)
    assert (await client.patch(ADMIN + "/nominations/1/approve")).status_code == 200
    assert await current_revision(session, 12) == 0
    for action in ("invalidate", "invalidate", "restore"):
        assert (await client.patch(MONITOR + "/vote/character/12/" + action)).status_code == 200
    assert await current_revision(session, 12) == 2
    for value in (True, False):
        r = await client.patch(ADMIN + "/questionnaire-submissions/12/v/1",
                               json={"invalidated": value})
        assert r.json()["affected_rows"] == 2
    for action in ("ban", "unban"):
        assert (await client.patch(ADMIN + "/users/v/" + action)).status_code == 200
    assert [await current_revision(session, y) for y in (10, 11, 12)] == [0, 2, 6]
    logs = (await client.get(MONITOR + "/audit-logs?user_id=v")).json()
    assert logs["total"] == 10 and "private answer" not in json.dumps(logs)
    assert all((e["actor_kind"], e["actor_id"]) == ("shared", "legacy-admin")
               and e["request_id"] for e in logs["items"])
    filtered = await client.get(MONITOR + "/audit-logs", params={
        "target_type": "raw_character", "target_id": "12", "vote_year": 12,
        "action": "invalidate", "page_size": 1,
    })
    assert filtered.json()["total"] == 2 and len(filtered.json()["items"]) == 1
    assert (await client.get(MONITOR + "/audit-logs", headers={"X-Admin-Secret": "bad"})).status_code == 403


@pytest.mark.asyncio
async def test_audit_failure_rolls_back_state_and_revision(session):
    session.add(User(id="v"))
    await session.commit()

    def fail(mapper, connection, target):
        raise RuntimeError("audit insert failed")

    event.listen(AdminAuditLog, "before_insert", fail)
    try:
        with pytest.raises(RuntimeError, match="audit insert failed"):
            await set_exclusion(session, SHARED_ADMIN, 12, "v", True, None, None)
    finally:
        event.remove(AdminAuditLog, "before_insert", fail)
    assert await session.get(VoterExclusion, (12, "v")) is None
    assert await current_revision(session, 12) == 0
    assert await session.scalar(select(func.count()).select_from(AdminAuditLog)) == 0
