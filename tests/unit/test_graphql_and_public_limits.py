"""Unit tests for M-1 (GraphQL limits & introspection) and M-2 (public REST bounds)."""

from __future__ import annotations

from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from src.apps.submit.router import router as submit_router
from src.apps.vote_objects.router import get_vote_objects_service
from src.common import config as config_module
from src.common.database import get_db_session
from src.common.redis import get_redis
from src.main import create_app


class _RecordingRedis:
    def __init__(self) -> None:
        self.set_calls: list[str] = []

    async def get(self, key: str):
        return None

    async def set(self, key: str, value: str, ex=None) -> None:
        self.set_calls.append(key)


@pytest.fixture(autouse=True)
def _restore_settings():
    yield
    config_module.reload_settings()


def _graphql_client(monkeypatch: pytest.MonkeyPatch, expose: str) -> TestClient:
    monkeypatch.setenv("EXPOSE_API_DOCS", expose)
    monkeypatch.setenv("NACOS_ENABLED", "false")
    config_module.reload_settings()
    return TestClient(create_app())


def test_introspection_disabled_in_prod_and_enabled_when_docs_exposed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    introspection_query = {"query": "{ __schema { queryType { name } } }"}

    prod_client = _graphql_client(monkeypatch, "false")
    resp = prod_client.post("/graphql", json=introspection_query)
    assert resp.status_code == 200
    body = resp.json()
    assert body.get("errors"), (
        "introspection must be rejected when EXPOSE_API_DOCS=false"
    )
    assert body["errors"][0]["extensions"]["error_kind"] == "BAD_REQUEST"

    # Normal __typename still works
    ok = prod_client.post("/graphql", json={"query": "{ __typename }"})
    assert ok.json()["data"]["__typename"] == "Query"

    # When EXPOSE_API_DOCS=true (test env codegen), introspection succeeds
    dev_client = _graphql_client(monkeypatch, "true")
    dev_resp = dev_client.post("/graphql", json=introspection_query)
    assert dev_resp.status_code == 200
    dev_body = dev_resp.json()
    assert not dev_body.get("errors")
    assert dev_body["data"]["__schema"]["queryType"]["name"] == "Query"


def test_graphql_rejects_excessive_aliases(monkeypatch: pytest.MonkeyPatch) -> None:
    client = _graphql_client(monkeypatch, "false")
    aliases = " ".join(f"a{i}: __typename" for i in range(16))
    resp = client.post("/graphql", json={"query": f"{{ {aliases} }}"})
    assert resp.status_code == 200
    body = resp.json()
    assert body.get("errors")
    assert "alias" in body["errors"][0]["message"].lower()


def test_graphql_rejects_oversized_batch_arguments(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client = _graphql_client(monkeypatch, "false")

    too_many_names = [f"char-{i}" for i in range(51)]
    resp = client.post(
        "/graphql",
        json={
            "query": (
                "query($names: [String!]!) { "
                "queryCharacterTrend(names: $names) { trend { hrs } } }"
            ),
            "variables": {"names": too_many_names},
        },
    )
    assert resp.status_code == 200
    assert resp.json()["errors"][0]["extensions"]["error_kind"] == "TOO_MANY_ITEMS"

    too_many_qids = [f"q{i}" for i in range(101)]
    resp_q = client.post(
        "/graphql",
        json={
            "query": (
                "query($ids: [String!]!) { "
                "queryQuestionnaire(questionsOfInterest: $ids) "
                "{ entries { questionId } } }"
            ),
            "variables": {"ids": too_many_qids},
        },
    )
    assert resp_q.status_code == 200
    assert resp_q.json()["errors"][0]["extensions"]["error_kind"] == "TOO_MANY_ITEMS"


def test_public_rest_pagination_and_vote_year_bounds(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("NACOS_ENABLED", "false")
    config_module.reload_settings()
    app = create_app()
    fake_redis = _RecordingRedis()

    class _EmptyVoteObjectsService:
        async def characters(self, year: int):
            return []

        async def music(self, year: int):
            return []

        async def detail(self, category: str, candidate_id: int):
            return None

    async def _override_redis():
        return fake_redis

    async def _override_db():
        yield SimpleNamespace()

    app.dependency_overrides[get_redis] = _override_redis
    app.dependency_overrides[get_db_session] = _override_db
    app.dependency_overrides[get_vote_objects_service] = (
        lambda: _EmptyVoteObjectsService()
    )

    client = TestClient(app)

    # /nominations/approved rejects negative/zero page and oversized page_size
    assert client.get("/api/v1/nominations/approved?page=-1").status_code == 422
    assert client.get("/api/v1/nominations/approved?page=0").status_code == 422
    assert client.get("/api/v1/nominations/approved?page_size=101").status_code == 422
    assert client.get("/api/v1/nominations/approved?page_size=0").status_code == 422

    # /vote-objects rejects out-of-range vote_year & candidate_id
    assert client.get("/api/v1/vote-objects/characters?vote_year=0").status_code == 422
    assert client.get("/api/v1/vote-objects/characters?vote_year=-5").status_code == 422
    assert client.get("/api/v1/vote-objects/music?vote_year=100000").status_code == 422
    assert client.get("/api/v1/vote-objects/character/0").status_code == 422

    # Empty vote_year result must NOT be cached in Redis (prevents key flooding)
    ok = client.get("/api/v1/vote-objects/characters?vote_year=9998")
    assert ok.status_code == 200
    assert ok.json() == []
    assert fake_redis.set_calls == []
    assert submit_router is not None
