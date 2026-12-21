"""B-057①:GET /admin/voteables 列表 + POST /admin/voteables/{id} 改 work_id。

复用 test_admin_routes_ext 的 app/db_session/admin_secret 夹具(同一 sqlite
内存引擎 + require_admin 环境)。
"""

from __future__ import annotations

import json

import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy import delete, select

from src.db_model.voteable import VoteableCharacter, VoteableMusic
from src.db_model.work import Work
from tests.integration.test_admin_routes_ext import (  # noqa: F401
    admin_secret,
    app,
    db_session,
    engine,
)

__all__ = ["engine", "app", "db_session", "admin_secret"]


async def _seed(db_session) -> dict:
    """一个 work + 两个角色(一个挂 work 一个不挂)+ 一个音乐。"""
    work = Work(
        name="东方风神录", type="old",
        image_url="https://cdn.example.com/work.jpg",
    )
    db_session.add(work)
    await db_session.flush()
    sanae = VoteableCharacter(
        name="东风谷早苗",
        name_jp="東風谷早苗",
        type="new",
        work_id=work.id,
        image_url="https://cdn.example.com/sanae.png",
        representative_color="#679253",
        appearance_order=0,
        aliases=["早苗", "sanae"],
    )
    reimu = VoteableCharacter(name="博丽灵梦", work_id=None)
    faith = VoteableMusic(
        name="信仰是为了虚幻之人",
        work_id=work.id,
        image_url="https://cdn.example.com/faith.jpg",
        music_url="https://cdn.example.com/faith.mp3",
        include=["东方风神录"],
    )
    db_session.add_all([sanae, reimu, faith])
    await db_session.commit()
    return {
        "work_id": work.id, "sanae_id": sanae.id,
        "reimu_id": reimu.id, "faith_id": faith.id,
    }


def _client(app) -> AsyncClient:
    return AsyncClient(transport=ASGITransport(app=app), base_url="http://test")


@pytest.mark.asyncio
@pytest.mark.parametrize("category", ["work", "character", "music"])
async def test_export_catalog_business_facts_and_reimport(
    app, db_session, admin_secret, category,
):
    from src.apps.admin.voteable_import_service import VoteableImportService

    await _seed(db_session)
    db_session.add(Work(name="未关联作品", type="book"))
    await db_session.commit()
    common = {
        "name_jp": "", "type": "", "first_appearance": None,
        "aliases": [], "old_id": None,
    }
    expected = {
        "work": [
            {"name": "东方风神录", "type": "old",
             "image_url": "https://cdn.example.com/work.jpg"},
            {"name": "未关联作品", "type": "book", "image_url": None},
        ],
        "character": [
            {
                **common, "name": "东风谷早苗", "name_jp": "東風谷早苗",
                "type": "new", "aliases": ["早苗", "sanae"],
                "work": "东方风神录", "work_type": "old",
                "image_url": "https://cdn.example.com/sanae.png",
                "representative_color": "#679253",
                "appearance_order": 0,
            },
            {
                **common, "name": "博丽灵梦", "work": None,
                "work_type": None, "image_url": None,
                "representative_color": None,
                "appearance_order": None,
            },
        ],
        "music": [{
            **common, "name": "信仰是为了虚幻之人",
            "work": "东方风神录", "work_type": "old",
            "image_url": "https://cdn.example.com/faith.jpg",
            "music_url": "https://cdn.example.com/faith.mp3",
            "include": ["东方风神录"],
        }],
    }[category]
    filenames = {
        "work": "works.json", "character": "characters.json",
        "music": "music.json",
    }
    path = f"/api/v1/admin/export/catalog?category={category}"
    headers = {"X-Admin-Secret": admin_secret}
    async with _client(app) as ac:
        response = await ac.get(path, headers=headers)
    assert response.status_code == 200
    assert response.json() == expected
    assert "application/json" in response.headers["content-type"]
    assert response.headers["content-disposition"] == (
        f'attachment; filename="{filenames[category]}"'
    )
    assert "\\u" not in response.text

    if category == "work":
        for model in (VoteableCharacter, VoteableMusic, Work):
            await db_session.execute(delete(model))
        await db_session.commit()
        async with _client(app) as ac:
            imported = await ac.post(
                "/api/v1/admin/works/import", headers=headers,
                json={"content": response.text, "dry_run": False},
            )
        assert imported.status_code == 200
        assert imported.json()["applied"] is True
    else:
        model = VoteableCharacter if category == "character" else VoteableMusic
        await db_session.execute(delete(model))
        await db_session.commit()
        result = await VoteableImportService(db_session).run(
            category, None, "json", json.dumps(response.json()), False,
        )
        assert result["conflicts"] == []
    async with _client(app) as ac:
        restored = await ac.get(path, headers=headers)
    assert restored.json() == expected


@pytest.mark.asyncio
async def test_import_works_preview_apply_and_preserve_links(
    app, db_session, admin_secret,
):
    ids = await _seed(db_session)
    db_session.add_all([
        Work(name="不变作品", type="CD"),
        Work(name="清单外作品", type="others"),
    ])
    await db_session.commit()
    body = {"content": json.dumps([
        {"name": "新增作品", "type": "book"},
        {"name": "东方风神录", "type": "new"},
        {"name": "不变作品", "type": "CD"},
    ])}
    headers = {"X-Admin-Secret": admin_secret}
    async with _client(app) as ac:
        preview = await ac.post(
            "/api/v1/admin/works/import", json=body, headers=headers,
        )
        assert preview.status_code == 200
        assert preview.json() == {
            "create": [{"name": "新增作品", "type": "book", "image_url": None}],
            "update": [{
                "name": "东方风神录", "type": "new", "previous_type": "old",
                "image_url": "https://cdn.example.com/work.jpg",
                "previous_image_url": "https://cdn.example.com/work.jpg",
            }],
            "unchanged": [{"name": "不变作品", "type": "CD", "image_url": None}],
            "errors": [], "applied": False,
        }
        before = (await db_session.execute(select(Work))).scalars().all()
        assert {w.name: w.type for w in before} == {
            "东方风神录": "old", "不变作品": "CD", "清单外作品": "others",
        }
        applied = await ac.post(
            "/api/v1/admin/works/import",
            json={**body, "dry_run": False}, headers=headers,
        )
    assert applied.status_code == 200
    assert applied.json()["applied"] is True
    db_session.expire_all()
    works = (await db_session.execute(select(Work))).scalars().all()
    assert {w.name: w.type for w in works} == {
        "东方风神录": "new", "不变作品": "CD", "清单外作品": "others",
        "新增作品": "book",
    }
    assert next(w.id for w in works if w.name == "东方风神录") == ids["work_id"]
    assert (await db_session.get(VoteableCharacter, ids["sanae_id"])).work_id == (
        ids["work_id"]
    )
    assert (await db_session.get(VoteableMusic, ids["faith_id"])).work_id == (
        ids["work_id"]
    )


@pytest.mark.asyncio
async def test_import_works_csv(app, db_session, admin_secret):
    async with _client(app) as ac:
        response = await ac.post(
            "/api/v1/admin/works/import",
            headers={"X-Admin-Secret": admin_secret},
            json={
                "format": "csv", "dry_run": False,
                "content": '\ufeffname,type\n"含,逗号作品",CD\n',
            },
        )
    assert response.status_code == 200
    assert response.json()["applied"] is True
    work = (await db_session.execute(select(Work))).scalar_one()
    assert (work.name, work.type) == ("含,逗号作品", "CD")


@pytest.mark.asyncio
@pytest.mark.parametrize("bad_row", [
    {"name": "", "type": "new"},
    {"name": "错误分类", "type": "invalid"},
    {"name": "新增作品", "type": "CD"},
])
async def test_import_works_errors_reject_entire_batch(
    app, db_session, admin_secret, bad_row,
):
    db_session.add(Work(name="已有作品", type="old"))
    await db_session.commit()
    async with _client(app) as ac:
        response = await ac.post(
            "/api/v1/admin/works/import",
            headers={"X-Admin-Secret": admin_secret},
            json={"dry_run": False, "content": json.dumps([
                {"name": "已有作品", "type": "new"},
                {"name": "新增作品", "type": "book"}, bad_row,
            ])},
        )
    assert response.status_code == 200
    assert response.json()["errors"][0]["row"] == 3
    assert response.json()["applied"] is False
    db_session.expire_all()
    works = (await db_session.execute(select(Work))).scalars().all()
    assert [(w.name, w.type) for w in works] == [("已有作品", "old")]


@pytest.mark.asyncio
@pytest.mark.parametrize("content", ["{", "{}", "name\n作品\n"])
async def test_import_works_document_errors(app, admin_secret, content):
    async with _client(app) as ac:
        response = await ac.post(
            "/api/v1/admin/works/import",
            headers={"X-Admin-Secret": admin_secret},
            json={"content": content},
        )
    assert response.status_code == 200
    assert response.json()["errors"][0]["row"] == 0
    assert response.json()["applied"] is False


@pytest.mark.asyncio
async def test_import_works_requires_admin(app, admin_secret):
    async with _client(app) as ac:
        response = await ac.post(
            "/api/v1/admin/works/import", json={"content": "[]"},
        )
    assert response.status_code == 403


@pytest.mark.asyncio
async def test_export_catalog_empty_and_invalid_category(app, admin_secret):
    async with _client(app) as ac:
        headers = {"X-Admin-Secret": admin_secret}
        empty = await ac.get(
            "/api/v1/admin/export/catalog?category=character", headers=headers,
        )
        invalid = await ac.get(
            "/api/v1/admin/export/catalog?category=unknown", headers=headers,
        )
    assert empty.status_code == 200
    assert empty.json() == []
    assert invalid.status_code == 422


@pytest.mark.asyncio
async def test_export_catalog_requires_admin(app, admin_secret):
    async with _client(app) as ac:
        response = await ac.get(
            "/api/v1/admin/export/catalog?category=character",
        )
    assert response.status_code == 403


@pytest.mark.asyncio
async def test_list_voteables_with_work_fields(app, db_session, admin_secret):
    ids = await _seed(db_session)
    async with _client(app) as ac:
        resp = await ac.get(
            "/api/v1/admin/voteables?category=character",
            headers={"X-Admin-Secret": admin_secret},
        )
    assert resp.status_code == 200
    data = resp.json()
    assert data["total"] == 2
    by_id = {row["id"]: row for row in data["items"]}
    sanae = by_id[ids["sanae_id"]]
    assert sanae["name"] == "东风谷早苗"
    assert sanae["nameJp"] == "東風谷早苗"
    assert sanae["workId"] == ids["work_id"]
    assert sanae["workName"] == "东方风神录"
    assert sanae["workType"] == "old"
    reimu = by_id[ids["reimu_id"]]
    assert reimu["workId"] is None and reimu["workName"] is None
    # 资源字段
    assert sanae["imageUrl"] == "https://cdn.example.com/sanae.png"
    assert sanae["aliases"] == ["早苗", "sanae"]
    assert reimu["imageUrl"] is None and reimu["aliases"] == []


@pytest.mark.asyncio
async def test_list_voteables_search_and_pagination(app, db_session, admin_secret):
    await _seed(db_session)
    headers = {"X-Admin-Secret": admin_secret}
    async with _client(app) as ac:
        resp = await ac.get(
            "/api/v1/admin/voteables?category=character&q=早苗", headers=headers
        )
        assert resp.status_code == 200
        assert resp.json()["total"] == 1
        resp2 = await ac.get(
            "/api/v1/admin/voteables?category=character&page=2&page_size=1",
            headers=headers,
        )
        assert resp2.status_code == 200
        body = resp2.json()
        assert body["total"] == 2 and len(body["items"]) == 1


@pytest.mark.asyncio
async def test_list_voteables_invalid_category(app, db_session, admin_secret):
    async with _client(app) as ac:
        resp = await ac.get(
            "/api/v1/admin/voteables?category=cp",
            headers={"X-Admin-Secret": admin_secret},
        )
    assert resp.status_code == 422


@pytest.mark.asyncio
async def test_update_voteable_work(app, db_session, admin_secret):
    ids = await _seed(db_session)
    work2 = Work(name="东方红魔乡", type="old")
    db_session.add(work2)
    await db_session.commit()
    headers = {"X-Admin-Secret": admin_secret}
    async with _client(app) as ac:
        # 改挂到另一个 work
        resp = await ac.post(
            f"/api/v1/admin/voteables/{ids['reimu_id']}",
            json={"category": "character", "work_id": work2.id},
            headers=headers,
        )
        assert resp.status_code == 200 and resp.json()["ok"] is True
        # 清空关联
        resp = await ac.post(
            f"/api/v1/admin/voteables/{ids['sanae_id']}",
            json={"category": "character", "work_id": None},
            headers=headers,
        )
        assert resp.status_code == 200
        # 不存在的 work → 409
        resp = await ac.post(
            f"/api/v1/admin/voteables/{ids['reimu_id']}",
            json={"category": "character", "work_id": 99999},
            headers=headers,
        )
        assert resp.status_code == 409
        resp = await ac.put(
            f"/api/v1/admin/voteables/{ids['reimu_id']}/resources",
            json={"category": "character", "representative_color": "red"},
            headers=headers,
        )
        assert resp.status_code == 422
        assert resp.json()["detail"] == "INVALID_REPRESENTATIVE_COLOR"
        resp = await ac.put(
            f"/api/v1/admin/voteables/{ids['sanae_id']}/resources",
            json={"category": "character", "representative_color": None,
                  "appearance_order": None},
            headers=headers,
        )
        assert resp.status_code == 200
        rows = (await ac.get(
            "/api/v1/admin/voteables?category=character", headers=headers
        )).json()
        sanae = next(row for row in rows["items"] if row["id"] == ids["sanae_id"])
        assert sanae["representativeColor"] is None
        assert sanae["appearanceOrder"] is None
        # 不存在的 voteable → 404
        resp = await ac.post(
            "/api/v1/admin/voteables/99999",
            json={"category": "character", "work_id": None},
            headers=headers,
        )
        assert resp.status_code == 404
    row = (await db_session.execute(
        select(VoteableCharacter).where(VoteableCharacter.id == ids["reimu_id"])
    )).scalar_one()
    await db_session.refresh(row)
    assert row.work_id == work2.id
    row2 = (await db_session.execute(
        select(VoteableCharacter).where(VoteableCharacter.id == ids["sanae_id"])
    )).scalar_one()
    await db_session.refresh(row2)
    assert row2.work_id is None


@pytest.mark.asyncio
async def test_voteables_require_admin(app, db_session):
    async with _client(app) as ac:
        resp = await ac.get("/api/v1/admin/voteables?category=character")
    assert resp.status_code == 403


@pytest.mark.asyncio
async def test_list_voteables_music_resource_fields(app, db_session, admin_secret):
    await _seed(db_session)
    async with _client(app) as ac:
        resp = await ac.get(
            "/api/v1/admin/voteables?category=music",
            headers={"X-Admin-Secret": admin_secret},
        )
    assert resp.status_code == 200
    row = resp.json()["items"][0]
    assert row["imageUrl"] == "https://cdn.example.com/faith.jpg"
    assert row["musicUrl"] == "https://cdn.example.com/faith.mp3"
    assert row["include"] == ["东方风神录"]
    assert "appearanceOrder" not in row


@pytest.mark.asyncio
async def test_update_voteable_resources_character(app, db_session, admin_secret):
    ids = await _seed(db_session)
    headers = {"X-Admin-Secret": admin_secret}
    async with _client(app) as ac:
        for invalid in (True, -1, 1.5, 2**31):
            resp = await ac.put(
                f"/api/v1/admin/voteables/{ids['reimu_id']}/resources",
                json={"category": "character", "appearance_order": invalid},
                headers=headers,
            )
            assert resp.status_code == 422
        resp = await ac.put(
            f"/api/v1/admin/voteables/{ids['reimu_id']}/resources",
            json={"category": "character",
                  "image_url": "https://cdn.example.com/reimu.png",
                  "aliases": ["灵梦", "红白"],
                  "appearance_order": 20,
                  "representative_color": "#b83d42"},
            headers=headers,
        )
        assert resp.status_code == 200 and resp.json()["ok"] is True
        # 空串 → 清空 image_url；aliases 并集
        resp = await ac.put(
            f"/api/v1/admin/voteables/{ids['sanae_id']}/resources",
            json={"category": "character", "image_url": "  ",
                  "aliases": ["青蛙子"]},
            headers=headers,
        )
        assert resp.status_code == 200

    db_session.expire_all()
    reimu = (await db_session.execute(
        select(VoteableCharacter).where(VoteableCharacter.id == ids["reimu_id"])
    )).scalar_one()
    assert reimu.image_url == "https://cdn.example.com/reimu.png"
    assert reimu.aliases == ["灵梦", "红白"]
    assert reimu.representative_color == "#B83D42"
    assert reimu.appearance_order == 20
    sanae = (await db_session.execute(
        select(VoteableCharacter).where(VoteableCharacter.id == ids["sanae_id"])
    )).scalar_one()
    assert sanae.image_url is None  # 清空
    assert sanae.aliases == ["青蛙子"]  # 管理端语义=整体替换
    assert sanae.representative_color == "#679253"  # 未提供色值，保留
    assert sanae.appearance_order == 0


@pytest.mark.asyncio
async def test_update_voteable_resources_music(app, db_session, admin_secret):
    ids = await _seed(db_session)
    headers = {"X-Admin-Secret": admin_secret}
    async with _client(app) as ac:
        resp = await ac.put(
            f"/api/v1/admin/voteables/{ids['faith_id']}/resources",
            json={"category": "music",
                  "music_url": "https://cdn.example.com/new.mp3",
                  "include": ["东方地灵殿"],
                  "image_url": "https://cdn.example.com/new.jpg"},
            headers=headers,
        )
        assert resp.status_code == 200
    db_session.expire_all()
    faith = (await db_session.execute(
        select(VoteableMusic).where(VoteableMusic.id == ids["faith_id"])
    )).scalar_one()
    assert faith.music_url == "https://cdn.example.com/new.mp3"
    assert faith.include == ["东方地灵殿"]  # 管理端语义=整体替换
    assert faith.image_url == "https://cdn.example.com/new.jpg"


@pytest.mark.asyncio
async def test_update_voteable_resources_validation(app, db_session, admin_secret):
    ids = await _seed(db_session)
    headers = {"X-Admin-Secret": admin_secret}
    async with _client(app) as ac:
        # 非 http(s) → 422
        resp = await ac.put(
            f"/api/v1/admin/voteables/{ids['reimu_id']}/resources",
            json={"category": "character", "image_url": "javascript:alert(1)"},
            headers=headers,
        )
        assert resp.status_code == 422
        # 不存在的 voteable → 404
        resp = await ac.put(
            "/api/v1/admin/voteables/999999/resources",
            json={"category": "character", "image_url": "https://x/y.png"},
            headers=headers,
        )
        assert resp.status_code == 404


@pytest.mark.asyncio
async def test_update_voteable_resources_requires_admin(app, db_session):
    ids = await _seed(db_session)
    async with _client(app) as ac:
        resp = await ac.put(
            f"/api/v1/admin/voteables/{ids['reimu_id']}/resources",
            json={"category": "character", "image_url": "https://x/y.png"},
        )
    assert resp.status_code == 403


@pytest.mark.asyncio
async def test_cache_stats_and_flush(app, db_session, admin_secret):
    """管理端缓存计数 + 手动刷新 + 白名单 scope 校验 + 鉴权。"""
    await _seed(db_session)
    headers = {"X-Admin-Secret": admin_secret}
    async with _client(app) as ac:
        # 触发公共接口写缓存（无候选也会写空响应缓存）
        r = await ac.get("/api/v1/vote-objects/characters?vote_year=2026")
        assert r.status_code == 200

        stats = (await ac.get("/api/v1/admin/cache/stats", headers=headers)).json()
        assert stats["counts"]["vote_objects"] >= 1
        assert "vote_objects" in stats["scopes"]

        flush = await ac.post(
            "/api/v1/admin/cache/flush",
            json={"scope": "vote_objects"},
            headers=headers,
        )
        assert flush.status_code == 200
        body = flush.json()
        assert body["ok"] is True and body["total"] >= 1

        stats2 = (await ac.get("/api/v1/admin/cache/stats", headers=headers)).json()
        assert stats2["counts"]["vote_objects"] == 0

        # 未知 scope → 422（白名单，不接受任意 pattern）
        bad = await ac.post(
            "/api/v1/admin/cache/flush", json={"scope": "nope"}, headers=headers
        )
        assert bad.status_code == 422

        # scope=all 正常
        allflush = await ac.post(
            "/api/v1/admin/cache/flush", json={"scope": "all"}, headers=headers
        )
        assert allflush.status_code == 200 and allflush.json()["ok"] is True

        # 无 secret → 403（路由级 require_admin）
        noauth = await ac.post(
            "/api/v1/admin/cache/flush", json={"scope": "all"}
        )
        assert noauth.status_code == 403


@pytest.mark.asyncio
async def test_work_cover_crud_and_import(app, db_session, admin_secret):
    headers = {"X-Admin-Secret": admin_secret}
    first = "https://cdn.example.com/cover.jpg"
    second = "https://cdn.example.com/cover2.png"
    async with _client(app) as ac:
        created = await ac.post(
            "/api/v1/admin/works", headers=headers,
            json={"name": "作品封面", "type": "CD", "image_url": first},
        )
        assert created.status_code == 200
        wid = created.json()["workId"]
        listed = await ac.get("/api/v1/admin/works", headers=headers)
        assert listed.json()["items"][0]["imageUrl"] == first
        same = await ac.post(
            f"/api/v1/admin/works/{wid}", headers=headers, json={"type": "book"},
        )
        assert same.status_code == 200
        public = await ac.get("/api/v1/vote-objects/works")
        assert public.json() == [{
            "workId": wid, "name": "作品封面", "type": "book", "imageUrl": first,
        }]
        bad = await ac.post(
            f"/api/v1/admin/works/{wid}", headers=headers,
            json={"image_url": "javascript:alert(1)"},
        )
        assert bad.status_code == 422
        body = {"content": json.dumps([
            {"name": "作品封面", "type": "book", "image_url": second},
        ])}
        preview = await ac.post(
            "/api/v1/admin/works/import", headers=headers, json=body,
        )
        assert preview.json()["update"][0]["previous_image_url"] == first
        assert preview.json()["update"][0]["image_url"] == second
        assert (await ac.get("/api/v1/vote-objects/works")).json()[0]["imageUrl"] == first
        applied = await ac.post(
            "/api/v1/admin/works/import", headers=headers,
            json={**body, "dry_run": False},
        )
        assert applied.json()["applied"] is True
        assert (await ac.get("/api/v1/vote-objects/works")).json()[0]["imageUrl"] == second
        clear = await ac.post(
            f"/api/v1/admin/works/{wid}", headers=headers, json={"image_url": None},
        )
        assert clear.status_code == 200
        assert (await ac.get("/api/v1/vote-objects/works")).json()[0]["imageUrl"] is None
