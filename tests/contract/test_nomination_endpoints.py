"""Contract tests for nomination admin + public endpoints (B-037)."""
import pytest
from httpx import AsyncClient, ASGITransport


@pytest.mark.asyncio
async def test_nominations_403_without_secret(app, admin_secret):
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as ac:
        resp = await ac.get("/api/v1/admin/nominations")
    assert resp.status_code == 403


@pytest.mark.asyncio
async def test_nominations_list_shape(app, admin_secret):
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as ac:
        resp = await ac.get(
            "/api/v1/admin/nominations?status=pending",
            headers={"X-Admin-Secret": admin_secret},
        )
    assert resp.status_code == 200
    data = resp.json()
    assert "items" in data and "total" in data


@pytest.mark.asyncio
async def test_approve_nomination_404(app, admin_secret):
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as ac:
        resp = await ac.patch(
            "/api/v1/admin/nominations/99999/approve",
            headers={"X-Admin-Secret": admin_secret},
        )
    assert resp.status_code == 404


@pytest.mark.asyncio
async def test_reject_nomination_404(app, admin_secret):
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as ac:
        resp = await ac.patch(
            "/api/v1/admin/nominations/99999/reject",
            json={"reason": "no"},
            headers={"X-Admin-Secret": admin_secret},
        )
    assert resp.status_code == 404


@pytest.mark.asyncio
async def test_approved_nominations_public_shape(app):
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as ac:
        resp = await ac.get("/api/v1/nominations/approved")
    assert resp.status_code == 200
    data = resp.json()
    assert "items" in data


@pytest.mark.asyncio
async def test_nomination_review_scopes(app, admin_secret):
    from src.common.config import get_settings
    from src.common.database import get_db_session
    from src.db_model.dojin_nomination import DojinNomination

    year = get_settings().vote_year
    async for session in app.dependency_overrides[get_db_session]():
        session.add_all([
            DojinNomination(id=1, vote_year=year, slot=1, vote_id="voter",
                            udid="current", url="https://example.com/current"),
            DojinNomination(id=2, vote_year=year, slot=None, vote_id="voter",
                            udid="withdrawn", url="https://example.com/withdrawn",
                            status="rejected", reject_reason="old reason"),
            DojinNomination(id=3, vote_year=year - 1, slot=1, vote_id="voter",
                            udid="past", url="https://example.com/past"),
            DojinNomination(id=4, vote_year=None, slot=None, vote_id="voter",
                            udid="unassigned", url="https://example.com/unassigned",
                            status="approved", reason="original reason"),
            DojinNomination(id=5, vote_year=year, slot=2, vote_id="voter",
                            udid="current2", url="https://example.com/current2"),
        ])
        await session.commit()

    headers = {"X-Admin-Secret": admin_secret}
    path = "/api/v1/admin/nominations"
    async with AsyncClient(
        transport=ASGITransport(app=app), base_url="http://test", headers=headers
    ) as ac:
        response = await ac.get(path)
        assert response.status_code == 200
        body = response.json()
        assert body["current_vote_year"] == year
        assert body["total"] == 2
        assert {item["id"]: item["slot"] for item in body["items"]} == {1: 1, 5: 2}
        assert all(item["vote_year"] == year for item in body["items"])

        # Records outside this year's active slots must be visible but read-only.
        for row_id in (2, 3, 4):
            assert (await ac.patch(f"{path}/{row_id}/approve")).status_code == 404
            assert (await ac.patch(f"{path}/{row_id}/reject", json={"reason": "new"})).status_code == 404

        history = (await ac.get(path, params={"scope": "history", "status": "all"})).json()
        assert history["total"] == 2
        history_items = {item["id"]: item for item in history["items"]}
        assert set(history_items) == {2, 3}
        assert history_items[2]["slot"] is None
        assert history_items[2]["status"] == "rejected"
        assert history_items[2]["reject_reason"] == "old reason"
        assert history_items[3]["status"] == "pending"

        legacy = (await ac.get(path, params={"scope": "legacy", "status": "all"})).json()
        assert legacy["total"] == 1
        item = legacy["items"][0]
        assert item["id"] == 4
        assert item["vote_id"] == "voter"
        assert item["udid"] == "unassigned"
        assert item["vote_year"] is None and item["slot"] is None
        assert item["status"] == "approved"
        assert item["reason"] == "original reason"
        assert (await ac.get(path, params={"scope": "unknown"})).status_code == 422

        assert (await ac.patch(f"{path}/1/approve")).status_code == 200
        assert (await ac.patch(f"{path}/5/reject", json={"reason": "new"})).status_code == 200
        current = (await ac.get(path, params={"status": "all"})).json()
        current_items = {item["id"]: item for item in current["items"]}
        assert current_items[1]["status"] == "approved"
        assert current_items[5]["status"] == "rejected"
        assert current_items[5]["reject_reason"] == "new"
