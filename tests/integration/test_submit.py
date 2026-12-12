"""Integration tests for submit endpoints using SQLite + fakeredis."""

import json
import os
from datetime import datetime, timedelta, timezone

import pytest
import pytest_asyncio
from httpx import ASGITransport, AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

os.environ.setdefault("DATABASE_URL", "sqlite+aiosqlite:///:memory:")
os.environ.setdefault("REDIS_URL", "redis://localhost:6379/15")
os.environ.setdefault("JWT_SECRET_KEY", "test-secret-key-do-not-use-in-prod")
os.environ.setdefault("VOTE_START_ISO", "2020-01-01T00:00:00+00:00")
os.environ.setdefault("VOTE_END_ISO", "2099-12-31T23:59:59+00:00")

from src.common.redis import get_redis as redis_dependency
from src.common.security.jwt import create_vote_token
from src.db_model.base import Base
from src.main import create_app


async def _complete_questionnaire(client, token):
    response = await client.post("/graphql", json={
        "query": "mutation($token: String!, $answers: JSON!) { submitPaperV2(voteToken: $token, answers: $answers) }",
        "variables": {"token": token, "answers": [
            {"questionnaireId": qid, "groupId": qid * 10,
             "activeQuestionId": qid * 100, "selectedOptionIds": [], "input": "回答"}
            for qid in (1, 2)
        ]},
    })
    assert response.status_code == 200
    assert response.json() == {"data": {"submitPaperV2": True}}


def _make_vote_token(user_id: str = "user-test-001") -> str:
    now = datetime.now(timezone.utc)
    return create_vote_token(user_id, now - timedelta(hours=1), now + timedelta(days=30))


@pytest_asyncio.fixture
async def client(monkeypatch, patch_redis):
    app = create_app()

    # Use in-memory SQLite
    engine = create_async_engine("sqlite+aiosqlite:///:memory:", future=True)
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    maker = async_sessionmaker(bind=engine, class_=AsyncSession, expire_on_commit=False)

    from src.apps.questionnaire.dao import QuestionnaireDAO
    from src.apps.questionnaire.service import QuestionnaireService
    from src.common.config import get_settings
    from src.db_model.user import User

    monkeypatch.setattr(get_settings(), "vote_year", 2026)
    async with maker() as session:
        session.add_all([
            User(id=uid)
            for uid in (
                "user-test-001",
                "user-paper-001",
                "user-paper-002",
                "user-paper-empty",
                "user-status-001",
                "user-owner-001",
                "user-other-001",
                "user-attacker-001",
                "user-victim-001",
                "user-stat-paper-001",
            )
        ])
        await session.commit()
        await QuestionnaireService(QuestionnaireDAO(session)).import_structure({
            "questionnaires": [
                {"id": qid, "key": key, "category": category, "required": required,
                 "questionGroups": [{"id": qid * 10, "order": 1,
                                     "questions": [{"id": qid * 100, "type": "Input"}]}]}
                for qid, key, category, required in (
                    (1, "a", "main", True), (2, "b", "extra", False),
                )
            ],
        })

    async def _override_db():
        async with maker() as s:
            yield s

    from src.common.database import get_db_session
    import src.api.graphql.resolvers.questionnaire_v2 as q2
    import src.api.graphql.resolvers.submit_bridge as bridge

    app.dependency_overrides[get_db_session] = _override_db
    monkeypatch.setattr("src.common.database.get_engine", lambda: engine)
    monkeypatch.setattr(q2, "get_db_session", _override_db)
    monkeypatch.setattr(bridge, "get_db_session", _override_db)

    async def _override_redis():
        return patch_redis

    # Depends captured the original callable before the autouse Redis fixture ran.
    app.dependency_overrides[redis_dependency] = _override_redis
    for module in (
        "src.common.middleware.rate_limit",
        "src.apps.submit.router",
        "src.api.graphql.resolvers.questionnaire_v2",
        "src.api.graphql.resolvers.submit_bridge",
    ):
        monkeypatch.setattr(f"{module}.get_redis_client", _override_redis)

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as c:
        c._session_maker = maker
        yield c

    await engine.dispose()


@pytest.mark.asyncio
async def test_submit_character_no_token(client):
    resp = await client.post("/api/v1/character/", json={
        "characters": [{"id": "博丽灵梦"}],
        "meta": {}
    })
    assert resp.status_code == 401
    assert resp.json()["detail"] == "VOTE_TOKEN_REQUIRED"


@pytest.mark.asyncio
async def test_submit_character_invalid_token(client):
    resp = await client.post("/api/v1/character/", json={
        "characters": [{"id": "博丽灵梦"}],
        "meta": {"vote_token": "totally.invalid.token"}
    })
    assert resp.status_code == 401


@pytest.mark.asyncio
async def test_submit_character_ok(client):
    token = _make_vote_token()
    await _complete_questionnaire(client, token)
    resp = await client.post("/api/v1/character/", json={
        "characters": [{"id": "博丽灵梦", "first": True, "reason": "最喜欢"}],
        "meta": {"vote_token": token}
    })
    assert resp.status_code == 200
    assert resp.json()["ok"] is True


@pytest.mark.asyncio
@pytest.mark.parametrize("kind,ballot", [
    ("character", {"characters": [{"id": "c1"}]}),
    ("music", {"music": [{"id": "m1"}]}),
    ("cp", {"cps": [{"id_a": "c1", "id_b": "c2"}]}),
])
async def test_incomplete_questionnaire_returns_actionable_rest_error(client, kind, ballot):
    token = _make_vote_token()
    response = await client.post(f"/api/v1/{kind}/", json={
        **ballot, "meta": {"vote_token": token},
    })
    assert response.status_code == 422
    assert response.json()["detail"] == "QUESTIONNAIRE_NOT_COMPLETED"


@pytest.mark.asyncio
async def test_graphql_vote_returns_completion_error_for_unsaved_answers(client):
    response = await client.post("/graphql", json={
        "query": "mutation($content: CharacterSubmitGQL!) { submitCharacterVote(content: $content) }",
        "variables": {"content": {
            "voteToken": _make_vote_token(), "characters": [{"id": "c1"}],
        }},
    })
    assert response.status_code == 200
    payload = response.json()
    assert payload["data"] is None
    error = payload["errors"][0]["extensions"]
    assert error["error_kind"] == "QUESTIONNAIRE_NOT_COMPLETED"
    assert error["human_readable_message"]


@pytest.mark.asyncio
async def test_submit_paper_ok(client):
    token = _make_vote_token("user-paper-001")
    papers = json.dumps([{"id": 1, "answer": [1]}, {"id": 2, "answer_str": "男"}])
    resp = await client.post("/api/v1/paper/", json={
        "papers_json": papers,
        "meta": {"vote_token": token}
    })
    assert resp.status_code == 200


@pytest.mark.asyncio
async def test_submit_paper_invalid_json(client):
    token = _make_vote_token("user-paper-002")
    resp = await client.post("/api/v1/paper/", json={
        "papers_json": "{not valid}",
        "meta": {"vote_token": token}
    })
    assert resp.status_code == 422


@pytest.mark.asyncio
async def test_submit_empty_paper_rejected(client):
    """R-03: "{}" 曾是「已完成问卷」的合法前提,现在提交期即拒绝。

    读侧门禁(历史存量行)见 tests/integration/test_paper_v2_validation.py。
    """
    token = _make_vote_token("user-paper-empty")
    resp = await client.post("/api/v1/paper/", json={
        "papers_json": "{}",
        "meta": {"vote_token": token}
    })
    assert resp.status_code == 422
    assert "为空" in resp.json()["detail"]


@pytest.mark.asyncio
async def test_voting_status_after_submit(client):
    token = _make_vote_token("user-status-001")
    await _complete_questionnaire(client, token)
    # Submit character
    await client.post("/api/v1/character/", json={
        "characters": [{"id": "博丽灵梦"}],
        "meta": {"vote_token": token}
    })
    # Check status: read-back is scoped by the vote_token, never by a raw vote_id
    resp = await client.post("/api/v1/voting-status/", json={"vote_token": token})
    assert resp.status_code == 200
    data = resp.json()
    assert data["characters"] is True
    assert data["musics"] is False


READBACK_ROUTES = [
    "/api/v1/get-character/",
    "/api/v1/get-music/",
    "/api/v1/get-cp/",
    "/api/v1/get-paper/",
    "/api/v1/get-dojin/",
    "/api/v1/voting-status/",
]


@pytest.mark.asyncio
@pytest.mark.parametrize("route", READBACK_ROUTES)
async def test_readback_rejects_raw_vote_id_without_token(client, route):
    """A bare vote_id must never be enough to read someone's submission."""
    resp = await client.post(route, json={"vote_id": "user-test-001"})
    assert resp.status_code == 401
    assert resp.json()["detail"] == "VOTE_TOKEN_REQUIRED"


@pytest.mark.asyncio
@pytest.mark.parametrize("route", READBACK_ROUTES)
async def test_readback_rejects_invalid_token(client, route):
    resp = await client.post(route, json={"vote_token": "totally.invalid.token"})
    assert resp.status_code == 401


@pytest.mark.asyncio
async def test_readback_is_scoped_to_token_user(client):
    """Another user's token cannot read my submission, even if it names my vote_id."""
    owner = _make_vote_token("user-owner-001")
    other = _make_vote_token("user-other-001")
    await _complete_questionnaire(client, owner)
    await client.post("/api/v1/character/", json={
        "characters": [{"id": "博丽灵梦"}], "meta": {"vote_token": owner}
    })

    mine = await client.post("/api/v1/get-character/", json={"vote_token": owner})
    assert mine.status_code == 200
    assert [c["id"] for c in mine.json()["characters"]] == ["博丽灵梦"]

    theirs = await client.post(
        "/api/v1/get-character/",
        json={"vote_token": other, "vote_id": "user-owner-001"},
    )
    assert theirs.status_code == 200
    assert theirs.json()["characters"] == []

    status = await client.post(
        "/api/v1/voting-status/",
        json={"vote_token": other, "vote_id": "user-owner-001"},
    )
    assert status.json()["characters"] is False


@pytest.mark.asyncio
async def test_submit_binds_vote_id_to_token_not_client_value(client):
    """A client-supplied meta.vote_id must not let a token holder write as someone else."""
    attacker = _make_vote_token("user-attacker-001")
    victim = _make_vote_token("user-victim-001")
    await _complete_questionnaire(client, attacker)
    resp = await client.post("/api/v1/character/", json={
        "characters": [{"id": "雾雨魔理沙"}],
        "meta": {"vote_token": attacker, "vote_id": "user-victim-001"},
    })
    assert resp.status_code == 200

    as_victim = await client.post("/api/v1/voting-status/", json={"vote_token": victim})
    assert as_victim.json() == {
        "characters": False, "musics": False, "cps": False, "papers": False, "dojin": False
    }
    as_attacker = await client.post("/api/v1/get-character/", json={"vote_token": attacker})
    assert [c["id"] for c in as_attacker.json()["characters"]] == ["雾雨魔理沙"]


@pytest.mark.asyncio
async def test_statistics_num_finished_paper(client):
    token = _make_vote_token("user-stat-paper-001")
    papers = json.dumps([{"id": 1, "answer": [1]}])
    await client.post("/api/v1/paper/", json={
        "papers_json": papers,
        "meta": {"vote_token": token}
    })
    resp = await client.post("/api/v1/voting-statistics/", json={})
    assert resp.status_code == 200
    data = resp.json()
    assert data["num_finished_paper"] >= 1


@pytest.mark.asyncio
async def test_removed_user_vote_token_rejected_across_rest_and_graphql(client):
    """H-8: a previously issued vote_token must stop working once removed=True."""
    from src.apps.user.dao import UserDAO
    from src.db_model.user import User

    user_id = "user-revoked-001"
    async with client._session_maker() as s:
        s.add(User(id=user_id))
        await s.commit()

    token = _make_vote_token(user_id)
    await _complete_questionnaire(client, token)

    # Ban / soft-delete the user
    async with client._session_maker() as s:
        await UserDAO(s).set_removed(user_id, removed=True)

    # REST submit & read-back must reject with 401 INVALID_TOKEN
    rest_submit = await client.post("/api/v1/character/", json={
        "characters": [{"id": "博丽灵梦"}],
        "meta": {"vote_token": token},
    })
    assert rest_submit.status_code == 401
    assert rest_submit.json()["detail"] == "INVALID_TOKEN"

    rest_read = await client.post("/api/v1/get-character/", json={"vote_token": token})
    assert rest_read.status_code == 401
    assert rest_read.json()["detail"] == "INVALID_TOKEN"

    # GraphQL vote submit & read-back must reject with INVALID_TOKEN
    gql_submit = await client.post("/graphql", json={
        "query": "mutation($c: CharacterSubmitGQL!) { submitCharacterVote(content: $c) }",
        "variables": {"c": {"voteToken": token, "characters": [{"id": "博丽灵梦"}]}},
    })
    assert gql_submit.json()["errors"][0]["extensions"]["error_kind"] == "INVALID_TOKEN"

    gql_read = await client.post("/graphql", json={
        "query": "query($t: String!) { getSubmitCharacterVote(voteToken: $t) { characters { id } } }",
        "variables": {"t": token},
    })
    assert gql_read.json()["errors"][0]["extensions"]["error_kind"] == "INVALID_TOKEN"

    # GraphQL questionnaire V2 submit & read-back must also reject
    gql_q2 = await client.post("/graphql", json={
        "query": "query($t: String!) { getPaperV2(voteToken: $t) }",
        "variables": {"t": token},
    })
    assert gql_q2.json()["errors"][0]["extensions"]["error_kind"] == "INVALID_TOKEN"


@pytest.mark.asyncio
async def test_rest_submit_ignores_client_created_at_and_attempt(client):
    """H-7: client-supplied meta.created_at/attempt must never pin a ballot."""
    from src.db_model.user import User

    user_id = "user-forged-time-001"
    async with client._session_maker() as s:
        s.add(User(id=user_id))
        await s.commit()

    token = _make_vote_token(user_id)
    await _complete_questionnaire(client, token)

    before = datetime.now(timezone.utc) - timedelta(seconds=5)
    r1 = await client.post("/api/v1/character/", json={
        "characters": [{"id": "博丽灵梦", "first": True}],
        "meta": {
            "vote_token": token,
            "created_at": "2099-01-01T00:00:00Z",
            "attempt": 999,
        },
    })
    assert r1.status_code == 200
    after = datetime.now(timezone.utc) + timedelta(seconds=5)

    read1 = await client.post("/api/v1/get-character/", json={"vote_token": token})
    assert read1.status_code == 200
    meta1 = read1.json()["meta"]
    ts1 = datetime.fromisoformat(meta1["created_at"].replace("Z", "+00:00"))
    if ts1.tzinfo is None:
        ts1 = ts1.replace(tzinfo=timezone.utc)
    assert meta1["attempt"] == 1
    assert before <= ts1 <= after

    # A normal subsequent edit must supersede the first ballot
    r2 = await client.post("/api/v1/character/", json={
        "characters": [{"id": "雾雨魔理沙", "first": True}],
        "meta": {"vote_token": token},
    })
    assert r2.status_code == 200
    read2 = await client.post("/api/v1/get-character/", json={"vote_token": token})
    assert [c["id"] for c in read2.json()["characters"]] == ["雾雨魔理沙"]
    assert read2.json()["meta"]["attempt"] == 2


@pytest.mark.asyncio
async def test_pause_and_resume_with_existing_vote_token(client, monkeypatch):
    from src.common.config import get_settings

    token = _make_vote_token()
    settings = get_settings()
    monkeypatch.setattr(settings, "vote_submissions_paused", True)
    for path, body in (
        ("character", {"characters": []}), ("music", {"music": []}),
        ("cp", {"cps": []}), ("paper", {"papers_json": "{}"}), ("dojin", {"dojins": []}),
    ):
        response = await client.post(f"/api/v1/{path}/", json={
            **body, "meta": {"vote_token": token},
        })
        assert (response.status_code, response.json()["detail"]) == (403, "VOTE_SUBMISSIONS_PAUSED")

    for query in (
        "mutation($t:String!){submitCharacterVote(content:{characters:[],voteToken:$t})}",
        "mutation($t:String!){submitMusicVote(content:{musics:[],voteToken:$t})}",
        "mutation($t:String!){submitCPVote(content:{cps:[],voteToken:$t})}",
        'mutation($t:String!){submitPaperVote(content:{paperJson:"{}",voteToken:$t})}',
        "mutation($t:String!){submitDojin(content:{dojins:[],voteToken:$t}){accepted}}",
        "mutation($t:String!){submitPaperV2(voteToken:$t,answers:[])}",
    ):
        response = await client.post("/graphql", json={"query": query, "variables": {"t": token}})
        assert response.json()["errors"][0]["extensions"]["error_kind"] == "VOTE_SUBMISSIONS_PAUSED"

    response = await client.post("/api/v1/voting-status/", json={"vote_token": token})
    assert response.status_code == 200
    monkeypatch.setattr(settings, "vote_submissions_paused", False)
    await _complete_questionnaire(client, token)


@pytest.mark.asyncio
async def test_existing_jwt_respects_updated_window_and_edition(client, monkeypatch):
    from src.common.config import get_settings

    settings = get_settings()
    token = _make_vote_token()
    body = {"characters": [], "meta": {"vote_token": token}}
    monkeypatch.setattr(settings, "vote_start_iso", "2020-01-01T00:00:00Z")
    monkeypatch.setattr(settings, "vote_end_iso", "2021-01-01T00:00:00Z")
    response = await client.post("/api/v1/character/", json=body)
    assert response.status_code == 403
    assert response.json()["detail"] == "VOTE_WINDOW_CLOSED"
    monkeypatch.setattr(settings, "vote_year", settings.vote_year + 1)
    response = await client.post("/api/v1/character/", json=body)
    assert response.status_code == 401


@pytest.mark.asyncio
async def test_public_counts_exclude_removed_account(client):
    from src.apps.submit.dao import SubmitDAO
    from src.db_model.dojin_nomination import DojinNomination
    from src.db_model.user import User

    old_id, new_id = "user-owner-001", "user-other-001"
    for uid in (old_id, new_id):
        token = _make_vote_token(uid)
        await _complete_questionnaire(client, token)
        response = await client.post("/api/v1/character/", json={
            "characters": [{"id": "博丽灵梦", "first": True}], "meta": {"vote_token": token},
        })
        assert response.status_code == 200

    async with client._session_maker() as session:
        user = await session.get(User, old_id)
        user.removed = True
        for uid in (old_id, new_id):
            session.add(DojinNomination(vote_year=2026, slot=1, vote_id=uid, udid="work-1", url="https://example.com",
                                        status="approved"))
        await session.commit()
        counts = await SubmitDAO(session).get_statistics()
        assert counts["num_user"] == counts["num_finished_voting"] == counts["num_character"] == 1
        approved = await SubmitDAO(session).list_approved_nominations(1, 10, vote_year=2026)
        assert [(row.udid, row.cnt) for row in approved] == [("work-1", 1)]


@pytest.mark.asyncio
async def test_nomination_routes_share_slots_and_remove_withdrawn_approvals(
    client, monkeypatch, patch_redis,
):
    from types import SimpleNamespace

    from src.apps.scraper.service import ScraperService
    from src.apps.submit.dao import SubmitDAO
    from src.common.config import get_settings

    settings = get_settings()
    monkeypatch.setattr(settings, "nomination_start_iso", "2020-01-01T00:00:00Z")
    monkeypatch.setattr(settings, "nomination_end_iso", "2099-12-31T23:59:59Z")
    monkeypatch.setattr(settings, "dojin_domain_allowlist_raw", "works.example")
    voter = "user-owner-001"
    token = _make_vote_token(voter)

    async def scrape(self, url):
        return SimpleNamespace(data=SimpleNamespace(udid=url.rsplit("/", 1)[1], ptime=None))

    monkeypatch.setattr(ScraperService, "scrape_url", scrape)

    def item(title):
        return dict(url=f"https://works.example/{title}", title=title, dojin_type="MUSIC",
                    author="author", reason="recommend")

    async def submit_rest(items):
        response = await client.post("/api/v1/dojin/", json={
            "meta": {"vote_token": token}, "dojins": items,
        })
        assert response.status_code == 200, response.text
        return response.json()

    assert (await submit_rest([item("A"), item("B")]))["accepted"] == 2
    async with client._session_maker() as db:
        dao = SubmitDAO(db)
        for row in await dao.current_nominations(voter, settings.vote_year):
            assert await dao.set_nomination_status(
                row.id, "approved", "moderator", None, vote_year=settings.vote_year,
            )
    public = "/api/v1/nominations/approved"
    assert {row["title"] for row in (await client.get(public)).json()["items"]} == {"A", "B"}

    cache_key = f"nominations:approved:{settings.vote_year}:1:50"
    assert await patch_redis.exists(cache_key)

    new_items = [{**item(name), "dojinType": "MUSIC"} for name in ("A", "C")]
    for entry in new_items:
        del entry["dojin_type"]
    edited = await client.post("/graphql", json={
        "query": """mutation($c:DojinSubmitGQL!){submitDojin(content:$c){accepted skipped{index}}}""",
        "variables": {"c": {"voteToken": token, "dojins": new_items}},
    })
    assert edited.json() == {"data": {"submitDojin": {"accepted": 1, "skipped": [{"index": 0}]}}}
    assert not await patch_redis.exists(cache_key)
    assert [row["title"] for row in (await client.get(public)).json()["items"]] == ["A"]

    bad = {**item("D"), "url": "https://out-of-scope.example/D"}
    partial = await submit_rest([item("E"), bad])
    assert partial["accepted"] == 1 and partial["rejected"][0]["index"] == 1
    assert (await submit_rest([bad]))["accepted"] == 0

    query = "query($t:String!){getSubmitDojinVote(voteToken:$t){dojins{title}}}"
    for read_token, expected in ((token, ["E", "C"]), (_make_vote_token("user-other-001"), [])):
        result = await client.post("/graphql", json={"query": query, "variables": {"t": read_token}})
        assert [r["title"] for r in result.json()["data"]["getSubmitDojinVote"]["dojins"]] == expected
    monkeypatch.setattr(settings, "vote_year", settings.vote_year + 1)
    result = await client.post("/api/v1/get-dojin/", json={"vote_token": _make_vote_token(voter)})
    assert result.json()["dojins"] == []


@pytest.mark.asyncio
async def test_old_vote_token_cannot_read_ballots(client, monkeypatch):
    from src.common.config import get_settings
    from src.common.security.jwt import create_session_token

    token = _make_vote_token()
    monkeypatch.setattr(get_settings(), "vote_year", 2027)
    response = await client.post("/api/v1/get-character/", json={"vote_token": token})
    assert response.status_code == 401
    assert response.json()["detail"] == "INVALID_TOKEN"
    response = await client.post("/graphql", json={
        "query": """query($t: String!) {
            getSubmitCharacterVote(voteToken: $t) { characters { id } }
        }""", "variables": {"t": token},
    })
    assert response.json()["errors"][0]["extensions"]["error_kind"] == "INVALID_TOKEN"
    response = await client.post("/user-token-status", json={
        "user_token": create_session_token("user-test-001"), "vote_token": token,
    })
    assert response.json() == {
        "status": "valid", "voting_status": None, "papers_json": None,
    }


@pytest.mark.asyncio
async def test_vote_retries_keep_one_snapshot_and_each_requests_telemetry(client):
    from sqlalchemy import select
    from src.common.crypto import aad_for, decrypt, ip_blind_index
    from src.db_model import RawCharacterSubmit, RawCPSubmit, RawMusicSubmit, SecurityEvent

    token = _make_vote_token()
    await _complete_questionnaire(client, token)
    for kind, model, ballot in (
        ("character", RawCharacterSubmit, {"characters": [{"id": "c1"}]}),
        ("music", RawMusicSubmit, {"music": [{"id": "m1"}]}),
        ("cp", RawCPSubmit, {"cps": [{"id_a": "c1", "id_b": "c2"}]}),
    ):
        for i in (1, 2):
            response = await client.post(f"/api/v1/{kind}/", json={
                **ballot, "meta": {
                    "vote_token": token, "user_ip": "203.0.113.8", "attempt": 77,
                    "additional_fingreprint": f"device-{i}", "fill_duration_ms": i * 100,
                    "client_env": {"lang": f"lang-{i}", "ua": "fake", "extra": "private"},
                },
            }, headers={"User-Agent": "test-agent", "X-Request-ID": f"{kind}-{i}"})
            assert response.status_code == 200
        async with client._session_maker() as db:
            raw = (await db.scalars(select(model))).one()
            events = (await db.scalars(select(SecurityEvent).where(
                SecurityEvent.event_type == f"vote_{kind}",
            ).order_by(SecurityEvent.request_id))).all()
            assert raw.attempt == 1 and raw.fill_duration_ms == 100
            assert [e.outcome for e in events] == ["accepted", "idempotent_noop"]
            for i, event in enumerate(events, 1):
                assert (event.business_row_id, event.business_attempt) == (raw.id, 1)
                assert (event.source, event.business_category) == ("rest", kind)
                assert (event.device_id, event.fill_duration_ms) == (f"device-{i}", i * 100)
                assert event.client_env == {"ua": "test-agent", "lang": f"lang-{i}"}
                assert event.ip_idx == ip_blind_index("127.0.0.1")
                assert decrypt(event.ip_enc, aad_for("security_event", "ip", event.id)) == "127.0.0.1"


@pytest.mark.asyncio
async def test_v2_retry_and_legacy_call_share_batch(client):
    from sqlalchemy import select
    from src.db_model import PaperAnswer, SecurityEvent

    token = _make_vote_token()
    query = """mutation($t:String!, $a:JSON!, $d:String!, $ms:Int!, $env:String!) {
        submitPaperV2(voteToken:$t, answers:$a, deviceId:$d, fillDurationMs:$ms, clientEnv:$env)
    }"""
    for i in (1, 2):
        result = await client.post("/graphql", json={
            "query": query, "variables": {
                "t": token, "d": f"device-{i}", "ms": i * 50,
                "env": json.dumps({"tz": "UTC", "ua": "fake", "payload": "private"}),
                "a": [{"questionnaireId": qid, "groupId": qid * 10,
                       "activeQuestionId": qid * 100, "selectedOptionIds": [], "input": "回答"}
                      for qid in (1, 2)],
            },
        }, headers={"User-Agent": "test-agent"})
        assert result.json() == {"data": {"submitPaperV2": True}}
    await _complete_questionnaire(client, token)
    async with client._session_maker() as db:
        assert list(await db.scalars(select(PaperAnswer.attempt))) == [1, 1]
        events = (await db.scalars(select(SecurityEvent))).all()
        assert all(e.event_type == "questionnaire_submit" and e.source == "graphql"
                   and e.business_category == "questionnaire" and e.business_attempt == 1
                   and e.business_row_id is None for e in events)
        assert sorted((e.fill_duration_ms or 0, e.device_id, e.outcome) for e in events) == [
            (0, None, "idempotent_noop"), (50, "device-1", "accepted"),
            (100, "device-2", "idempotent_noop"),
        ]
        assert all(e.client_env == {"ua": "test-agent", "tz": "UTC"}
                   for e in events if e.device_id)


@pytest.mark.asyncio
async def test_rejected_vote_never_trusts_client_identity(client, patch_redis):
    from sqlalchemy import select
    from src.db_model import RawCharacterSubmit, SecurityEvent

    for i, token in enumerate(("invalid", _make_vote_token(), _make_vote_token())):
        if i == 2:
            await patch_redis.set("lock-submit-user-test-001", "held", ex=5)
        response = await client.post("/api/v1/character/", json={
            "characters": [{"id": "c1"}],
            "meta": {"vote_token": token, "vote_id": "forged", "fill_duration_ms": 123},
        })
        assert response.status_code == (401, 422, 429)[i]
    async with client._session_maker() as db:
        assert await db.scalar(select(RawCharacterSubmit.id)) is None
        events = (await db.scalars(select(SecurityEvent))).all()
        assert len(events) == 3
        assert {e.reason_code: e.user_id for e in events} == {
            "INVALID_TOKEN": None, "QUESTIONNAIRE_NOT_COMPLETED": "user-test-001",
            "SUBMIT_LOCKED": "user-test-001",
        }
        assert all(e.outcome == "rejected" and e.business_attempt is None
                   and e.fill_duration_ms == 123 for e in events)


@pytest.mark.asyncio
async def test_rejected_input_before_service_has_no_unverified_identity(client, caplog):
    from sqlalchemy import select
    from src.db_model import SecurityEvent

    response = await client.post("/api/v1/character/", json={
        "meta": {"vote_id": "forged", "fill_duration_ms": 42, "additional_fingreprint": "first"},
    })
    assert response.status_code == 422
    response = await client.post("/graphql", json={
        "query": 'mutation{requestEmailCode(email:"private-invalid-contact")}',
    })
    assert response.json()["errors"][0]["extensions"]["error_kind"] == "INVALID_EMAIL"
    assert "private-invalid-contact" not in caplog.text
    async with client._session_maker() as db:
        events = (await db.scalars(select(SecurityEvent))).all()
        assert sorted((e.source, e.event_type, e.reason_code) for e in events) == [
            ("graphql", "auth_send_code", "INVALID_EMAIL"),
            ("rest", "vote_character", "INVALID_CONTENT"),
        ]
        assert all(e.user_id is None and e.outcome == "rejected" for e in events)
        vote, = [e for e in events if e.event_type == "vote_character"]
        assert (vote.device_id, vote.fill_duration_ms) == ("first", 42)
