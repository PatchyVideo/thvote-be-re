"""Admin endpoints: compute-results, import-candidates, finalize-ranking."""

from __future__ import annotations

import json
import logging
import secrets
from typing import Literal, Optional

import redis.asyncio as aioredis
from fastapi import APIRouter, BackgroundTasks, Depends, Header, HTTPException
from fastapi.responses import Response, StreamingResponse
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from src.apps.admin.deps import AdminPrincipal, require_admin
from src.apps.admin.catalog_export_service import (
    CatalogCategory,
    CatalogExportService,
)
from src.apps.admin.schemas import (
    ActivityLogResponse,
    BanResponse,
    CandidateFieldsResponse,
    CandidateImportRequest,
    CandidateImportResponse,
    CandidateListResponse,
    CandidateUpdateRequest,
    ComputeResultsResponse,
    FinalizeRankingResponse,
    ImportCandidatesRequest,
    ImportCandidatesResponse,
    NominationListResponse,
    NominationRejectRequest,
    StatsResponse,
    SyncHistoryResponse,
    SyncStartRequest,
    SyncStartResponse,
    SyncStatusResponse,
    UserDetailResponse,
    UserListResponse,
    VoteableResourceUpdate,
    WorkImportRequest,
    WorkImportResponse,
)
from src.apps.admin.service import AdminService, SyncService
from src.apps.admin.sync.progress import set_current_run
from src.apps.admin.voteable_import_service import (
    VoteableImportService,
    normalize_representative_color,
)
from src.apps.admin.work_service import WorkService, clean_work_image_url
from src.common.cache import invalidate_prefix
from src.apps.result.compute_dao import (
    ComputeDAO,
    RankingAlreadyFinalized,
    StaleRanking,
)
from src.apps.result.compute_service import ComputeInProgressError, ComputeService
from src.apps.result.dao import ResultNotComputedError
from src.common.config import Settings, get_settings
from src.common.database import get_db_session, get_session_maker
from src.common.exceptions import AppException
from src.common.redis import get_redis

_logger = logging.getLogger(__name__)

router = APIRouter(
    prefix="/admin",
    tags=["admin"],
    # B-049:统一鉴权闸门(secret 必填 + IP 白名单,fail-closed)。
    dependencies=[Depends(require_admin)],
)


def _check_admin_secret(settings: Settings, secret: Optional[str]) -> None:
    # belt-and-suspenders:router 级 require_admin 已是主闸门,这里保留仅为
    # 冗余兜底(同样返回 403),不再是唯一防线。
    if settings.admin_secret and (
        not secret or not secrets.compare_digest(secret, settings.admin_secret)
    ):
        raise HTTPException(status_code=403, detail="FORBIDDEN")


async def get_admin_service(
    actor: AdminPrincipal = Depends(require_admin),
    session: AsyncSession = Depends(get_db_session),
    redis: aioredis.Redis = Depends(get_redis),
    settings: Settings = Depends(get_settings),
) -> AdminService:
    compute_dao = ComputeDAO(session)
    compute_svc = ComputeService(compute_dao, redis, settings)
    return AdminService(compute_svc, compute_dao, session, actor)


@router.post("/compute-results", response_model=ComputeResultsResponse)
async def compute_results(
    vote_year: Optional[int] = None,
    x_admin_secret: Optional[str] = Header(None),
    service: AdminService = Depends(get_admin_service),
    settings: Settings = Depends(get_settings),
) -> ComputeResultsResponse:
    _check_admin_secret(settings, x_admin_secret)
    year = settings.vote_year if vote_year is None else vote_year
    try:
        result = await service.compute_results(year)
        return ComputeResultsResponse(**result)
    except ComputeInProgressError:
        # ComputeInProgressError 是 AppException 子类,必须排在通用分支前面,
        # 否则会被下面的 except AppException 吞掉,丢失 409 语义。
        raise HTTPException(status_code=409, detail="COMPUTE_IN_PROGRESS")
    except AppException as exc:
        # 例如 WHITELIST_EMPTY(compute_service.py)——同 user/router.py 的
        # _raise_http 约定:details 是 int 就当 HTTP 状态码,否则兜底 500。
        status = int(exc.details) if isinstance(exc.details, int) else 500
        raise HTTPException(status_code=status, detail=exc.message)


@router.post("/import-candidates", response_model=ImportCandidatesResponse)
async def import_candidates(
    body: ImportCandidatesRequest,
    x_admin_secret: Optional[str] = Header(None),
    service: AdminService = Depends(get_admin_service),
    settings: Settings = Depends(get_settings),
    redis: aioredis.Redis = Depends(get_redis),
) -> ImportCandidatesResponse:
    _check_admin_secret(settings, x_admin_secret)
    count = await service.import_candidates(body)
    await _clear_vote_objects_cache(redis)
    return ImportCandidatesResponse(imported=count)


@router.post("/finalize-ranking", response_model=FinalizeRankingResponse)
async def finalize_ranking(
    vote_year: Optional[int] = None,
    overwrite: bool = False,
    x_admin_secret: Optional[str] = Header(None),
    service: AdminService = Depends(get_admin_service),
    settings: Settings = Depends(get_settings),
) -> FinalizeRankingResponse:
    _check_admin_secret(settings, x_admin_secret)
    year = vote_year or settings.vote_year
    try:
        saved = await service.finalize_ranking(year, overwrite=overwrite)
    except StaleRanking:
        raise HTTPException(status_code=409, detail="RESULT_SNAPSHOT_STALE")
    except RankingAlreadyFinalized:
        raise HTTPException(status_code=409, detail="RANKING_ALREADY_FINALIZED")
    except ResultNotComputedError:
        raise HTTPException(status_code=503, detail="RESULT_NOT_COMPUTED")
    return FinalizeRankingResponse(vote_year=year, saved=saved)


def _user_to_item(u) -> dict:
    """Flatten an account + its identity rows into the admin list shape.

    The wire shape predates the user_identity table; email/phone and the
    two verified flags are derived so admin-ui needs no change.
    """
    email = u.identity("email")
    phone = u.identity("phone")
    return {
        "id": u.id,
        "nickname": u.nickname,
        "email": email.subject_plain if email is not None else None,
        "phone": phone.subject_plain if phone is not None else None,
        "email_verified": bool(email is not None and email.verified),
        "phone_verified": bool(phone is not None and phone.verified),
        "register_date": u.register_date.isoformat() if u.register_date else None,
        "removed": u.removed,
    }


@router.get("/users", response_model=UserListResponse)
async def list_users(
    email: Optional[str] = None,
    phone: Optional[str] = None,
    page: int = 1,
    page_size: int = 20,
    x_admin_secret: Optional[str] = Header(None),
    service: AdminService = Depends(get_admin_service),
    settings: Settings = Depends(get_settings),
) -> UserListResponse:
    _check_admin_secret(settings, x_admin_secret)
    data = await service.list_users(email, phone, page, page_size)
    items = [_user_to_item(u) for u in data["items"]]
    return UserListResponse(items=items, total=data["total"])


@router.get("/users/{user_id}", response_model=UserDetailResponse)
async def get_user_detail(
    user_id: str,
    x_admin_secret: Optional[str] = Header(None),
    service: AdminService = Depends(get_admin_service),
    settings: Settings = Depends(get_settings),
) -> UserDetailResponse:
    _check_admin_secret(settings, x_admin_secret)
    result = await service.get_user_detail(user_id)
    if result is None:
        raise HTTPException(status_code=404, detail="USER_NOT_FOUND")
    return UserDetailResponse(
        user=_user_to_item(result["user"]),
        vote_submitted=result["vote_submitted"],
    )


@router.patch("/users/{user_id}/ban", response_model=BanResponse)
async def ban_user(
    user_id: str,
    x_admin_secret: Optional[str] = Header(None),
    service: AdminService = Depends(get_admin_service),
    settings: Settings = Depends(get_settings),
) -> BanResponse:
    _check_admin_secret(settings, x_admin_secret)
    user = await service.ban_user(user_id)
    if user is None:
        raise HTTPException(status_code=404, detail="USER_NOT_FOUND")
    await _clear_nominations_cache(service.compute_service.redis)
    return BanResponse(removed=user.removed)


@router.patch("/users/{user_id}/unban", response_model=BanResponse)
async def unban_user(
    user_id: str,
    x_admin_secret: Optional[str] = Header(None),
    service: AdminService = Depends(get_admin_service),
    settings: Settings = Depends(get_settings),
) -> BanResponse:
    _check_admin_secret(settings, x_admin_secret)
    user = await service.unban_user(user_id)
    if user is None:
        raise HTTPException(status_code=404, detail="USER_NOT_FOUND")
    await _clear_nominations_cache(service.compute_service.redis)
    return BanResponse(removed=user.removed)


@router.get("/stats", response_model=StatsResponse)
async def get_stats(
    vote_year: Optional[int] = None,
    x_admin_secret: Optional[str] = Header(None),
    service: AdminService = Depends(get_admin_service),
    settings: Settings = Depends(get_settings),
) -> StatsResponse:
    _check_admin_secret(settings, x_admin_secret)
    data = await service.get_stats(vote_year)
    return StatsResponse(**data)


@router.get("/ranking/preview")
async def preview_ranking(
    category: str = "character",
    vote_year: Optional[int] = None,
    limit: int = 50,
    x_admin_secret: Optional[str] = Header(None),
    service: AdminService = Depends(get_admin_service),
    settings: Settings = Depends(get_settings),
) -> dict:
    _check_admin_secret(settings, x_admin_secret)
    entries = await service.get_ranking_preview(vote_year, category, limit)
    return {"category": category, "entries": entries}


@router.get("/candidates", response_model=CandidateListResponse)
async def list_candidates(
    category: str = "character",
    vote_year: Optional[int] = None,
    q: Optional[str] = None,
    page: int = 1,
    page_size: int = 50,
    x_admin_secret: Optional[str] = Header(None),
    service: AdminService = Depends(get_admin_service),
    settings: Settings = Depends(get_settings),
) -> CandidateListResponse:
    _check_admin_secret(settings, x_admin_secret)
    year = vote_year or settings.vote_year
    data = await service.list_candidates(category, year, q, page, page_size)
    items = [
        {
            "id": r["id"], "vote_year": r["vote_year"], "name": r["name"],
            "voteable_id": r["voteable_id"], "sort_order": r["sort_order"],
            "name_jp": r.get("name_jp", ""),
            "type": r.get("type", ""),
            "origin": r.get("work_name", ""),
            "first_appearance": r.get("first_appearance"),
            "album": r.get("work_name", ""),
        }
        for r in data["items"]
    ]
    return CandidateListResponse(items=items, total=data["total"])


@router.get("/candidates/fields", response_model=CandidateFieldsResponse)
async def candidate_fields(
    category: str = "character",
    x_admin_secret: Optional[str] = Header(None),
    service: AdminService = Depends(get_admin_service),
    settings: Settings = Depends(get_settings),
) -> CandidateFieldsResponse:
    _check_admin_secret(settings, x_admin_secret)
    return CandidateFieldsResponse(
        category=category, fields=service.get_candidate_fields(category)
    )


@router.post("/candidates/import", response_model=CandidateImportResponse)
async def import_candidates_content(
    body: CandidateImportRequest,
    x_admin_secret: Optional[str] = Header(None),
    service: AdminService = Depends(get_admin_service),
    settings: Settings = Depends(get_settings),
    redis: aioredis.Redis = Depends(get_redis),
) -> CandidateImportResponse:
    _check_admin_secret(settings, x_admin_secret)
    result = await service.import_candidates_from_content(
        body.vote_year, body.category, body.format, body.content, body.dry_run
    )
    if "parse_error" in result:
        raise HTTPException(status_code=400, detail=result["parse_error"])
    if result.get("applied") and result.get("imported"):
        await _clear_vote_objects_cache(redis)
    return CandidateImportResponse(**result)


@router.put("/candidates/{candidate_id}")
async def update_candidate(
    candidate_id: int,
    body: CandidateUpdateRequest,
    x_admin_secret: Optional[str] = Header(None),
    service: AdminService = Depends(get_admin_service),
    settings: Settings = Depends(get_settings),
    redis: aioredis.Redis = Depends(get_redis),
) -> dict:
    _check_admin_secret(settings, x_admin_secret)
    result = await service.update_candidate(candidate_id, body.category, body.fields)
    if result == "not_found":
        raise HTTPException(status_code=404, detail="CANDIDATE_NOT_FOUND")
    if result == "invalid_fields":
        raise HTTPException(status_code=422, detail="投票对象不存在或排序格式不正确")
    if result == "conflict":
        raise HTTPException(status_code=409, detail="CANDIDATE_NAME_CONFLICT")
    await _clear_vote_objects_cache(redis)
    return {"ok": True}


@router.delete("/candidates/{candidate_id}")
async def delete_candidate(
    candidate_id: int,
    category: str = "character",
    x_admin_secret: Optional[str] = Header(None),
    service: AdminService = Depends(get_admin_service),
    settings: Settings = Depends(get_settings),
    redis: aioredis.Redis = Depends(get_redis),
) -> dict:
    _check_admin_secret(settings, x_admin_secret)
    deleted = await service.delete_candidate(candidate_id, category)
    if not deleted:
        raise HTTPException(status_code=404, detail="CANDIDATE_NOT_FOUND")
    await _clear_vote_objects_cache(redis)
    return {"ok": True}


@router.get("/candidates/merges")
async def list_candidate_merges(
    category: str = "character",
    vote_year: Optional[int] = None,
    x_admin_secret: Optional[str] = Header(None),
    service: AdminService = Depends(get_admin_service),
    settings: Settings = Depends(get_settings),
) -> dict:
    _check_admin_secret(settings, x_admin_secret)
    year = vote_year or settings.vote_year
    return {"items": await service.list_merges(category, year)}


@router.post("/candidates/{candidate_id}/merge-into/{target_id}")
async def merge_candidate(
    candidate_id: int,
    target_id: int,
    category: str = "character",
    x_admin_secret: Optional[str] = Header(None),
    service: AdminService = Depends(get_admin_service),
    settings: Settings = Depends(get_settings),
    redis: aioredis.Redis = Depends(get_redis),
) -> dict:
    _check_admin_secret(settings, x_admin_secret)
    result = await service.merge_candidate(candidate_id, target_id, category)
    if result == "not_found":
        raise HTTPException(status_code=404, detail="CANDIDATE_NOT_FOUND")
    if result == "target_not_found":
        raise HTTPException(status_code=404, detail="TARGET_NOT_FOUND")
    if result == "self":
        raise HTTPException(status_code=400, detail="CANNOT_MERGE_SELF")
    await _clear_vote_objects_cache(redis)
    return {"ok": True}


@router.post("/candidates/{candidate_id}/unmerge")
async def unmerge_candidate(
    candidate_id: int,
    category: str = "character",
    x_admin_secret: Optional[str] = Header(None),
    service: AdminService = Depends(get_admin_service),
    settings: Settings = Depends(get_settings),
    redis: aioredis.Redis = Depends(get_redis),
) -> dict:
    _check_admin_secret(settings, x_admin_secret)
    result = await service.unmerge_candidate(candidate_id, category)
    if result == "not_found":
        raise HTTPException(status_code=404, detail="CANDIDATE_NOT_FOUND")
    await _clear_vote_objects_cache(redis)
    return {"ok": True}


def _nomination_to_item(n) -> dict:
    return {
        "id": n.id,
        "vote_id": n.vote_id,
        "vote_year": n.vote_year,
        "slot": n.slot,
        "udid": n.udid,
        "url": n.url,
        "title": n.title,
        "author": n.author,
        "dojin_type": n.dojin_type,
        "publish_date": n.publish_date.isoformat() if n.publish_date else None,
        "status": n.status,
        "reason": n.reason,
        "reject_reason": n.reject_reason,
        "created_at": n.created_at.isoformat(),
    }


@router.get("/nominations", response_model=NominationListResponse)
async def list_nominations(
    status: str = "pending",
    scope: Literal["current", "history", "legacy"] = "current",
    page: int = 1,
    page_size: int = 50,
    x_admin_secret: Optional[str] = Header(None),
    service: AdminService = Depends(get_admin_service),
    settings: Settings = Depends(get_settings),
) -> NominationListResponse:
    _check_admin_secret(settings, x_admin_secret)
    data = await service.list_nominations(
        status, page, page_size, vote_year=settings.vote_year, scope=scope
    )
    items = [_nomination_to_item(n) for n in data["items"]]
    return NominationListResponse(
        items=items, total=data["total"], current_vote_year=settings.vote_year
    )


@router.patch("/nominations/{nomination_id}/approve")
async def approve_nomination(
    nomination_id: int,
    x_admin_secret: Optional[str] = Header(None),
    service: AdminService = Depends(get_admin_service),
    settings: Settings = Depends(get_settings),
    redis: aioredis.Redis = Depends(get_redis),
) -> dict:
    _check_admin_secret(settings, x_admin_secret)
    ok = await service.review_nomination(
        nomination_id, approve=True, reason="", vote_year=settings.vote_year
    )
    if not ok:
        raise HTTPException(status_code=404, detail="NOMINATION_NOT_FOUND")
    await _clear_nominations_cache(redis)
    return {"ok": True}


@router.patch("/nominations/{nomination_id}/reject")
async def reject_nomination(
    nomination_id: int,
    body: NominationRejectRequest,
    x_admin_secret: Optional[str] = Header(None),
    service: AdminService = Depends(get_admin_service),
    settings: Settings = Depends(get_settings),
    redis: aioredis.Redis = Depends(get_redis),
) -> dict:
    _check_admin_secret(settings, x_admin_secret)
    ok = await service.review_nomination(
        nomination_id, approve=False, reason=body.reason, vote_year=settings.vote_year
    )
    if not ok:
        raise HTTPException(status_code=404, detail="NOMINATION_NOT_FOUND")
    await _clear_nominations_cache(redis)
    return {"ok": True}


@router.get("/activity-logs", response_model=ActivityLogResponse)
async def list_activity_logs(
    user_id: Optional[str] = None,
    action: Optional[str] = None,
    since: Optional[str] = None,
    page: int = 1,
    page_size: int = 50,
    x_admin_secret: Optional[str] = Header(None),
    service: AdminService = Depends(get_admin_service),
    settings: Settings = Depends(get_settings),
) -> ActivityLogResponse:
    _check_admin_secret(settings, x_admin_secret)
    data = await service.list_activity_logs(user_id, action, since, page, page_size)
    items = [
        {
            "id": r.id, "event_type": r.event_type,
            "user_id": r.user_id, "requester_ip": r.requester_ip,
            "created_at": r.created_at.isoformat() if r.created_at else None,
        }
        for r in data["items"]
    ]
    return ActivityLogResponse(items=items, total=data["total"])


@router.get("/export/catalog")
async def export_catalog(
    category: CatalogCategory,
    session: AsyncSession = Depends(get_db_session),
) -> Response:
    rows = await CatalogExportService(session).export(category)
    filename = {
        "work": "works.json", "character": "characters.json",
        "music": "music.json",
    }[category]
    return Response(
        content=json.dumps(rows, ensure_ascii=False, indent=2) + "\n",
        media_type="application/json",
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )


@router.get("/export/votes")
async def export_votes(
    vote_year: int,
    category: str,
    x_admin_secret: Optional[str] = Header(None),
    service: AdminService = Depends(get_admin_service),
    settings: Settings = Depends(get_settings),
) -> StreamingResponse:
    _check_admin_secret(settings, x_admin_secret)
    filename = f"votes_{vote_year}_{category}.csv"
    return StreamingResponse(
        service.export_votes_csv(vote_year, category),
        media_type="text/csv",
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )


# ── Sync endpoints ────────────────────────────────────────────────────────────


async def get_sync_service(
    session: AsyncSession = Depends(get_db_session),
    redis: aioredis.Redis = Depends(get_redis),
    settings: Settings = Depends(get_settings),
    session_maker: async_sessionmaker = Depends(get_session_maker),
) -> SyncService:
    return SyncService(session, session_maker, redis, settings)


async def _run_all_collections_bg(
    run_id: str,
    request: SyncStartRequest,
    settings,
    redis,
    session_maker: async_sessionmaker,
) -> None:
    import pymongo
    from src.apps.admin.sync.runner import COLLECTION_CONFIG, run_collection

    uri = settings.mongodb_uri
    client = pymongo.MongoClient(uri)
    total_inserted = total_skipped = total_errors = 0
    collections_to_run = request.collections or [cfg[1] for cfg in COLLECTION_CONFIG]
    status = "completed"

    try:
        for db_attr, coll_name, pg_table, mapper, _ in COLLECTION_CONFIG:
            if coll_name not in collections_to_run:
                continue
            db_name = getattr(settings, db_attr)
            ins, skp, err = await run_collection(
                mongo_db=client[db_name],
                collection_name=coll_name,
                pg_table=pg_table,
                mapper=mapper,
                run_id=run_id,
                batch_size=request.batch_size,
                redis=redis,
                session_maker=session_maker,
                error_path=f"migrate_errors_{run_id[:8]}.jsonl",
            )
            total_inserted += ins
            total_skipped += skp
            total_errors += err
    except Exception as exc:
        _logger.error("Sync run %s failed: %s", run_id, exc)
        status = "failed"
    finally:
        client.close()
        async with session_maker() as session:
            svc = SyncService(session, session_maker, redis, settings)
            await svc.complete_run(
                run_id, total_inserted, total_skipped, total_errors, status
            )


@router.post("/sync/start", response_model=SyncStartResponse, status_code=202)
async def start_sync(
    body: SyncStartRequest,
    background_tasks: BackgroundTasks,
    x_admin_secret: Optional[str] = Header(None),
    service: SyncService = Depends(get_sync_service),
    settings: Settings = Depends(get_settings),
    redis: aioredis.Redis = Depends(get_redis),
    session_maker: async_sessionmaker = Depends(get_session_maker),
) -> SyncStartResponse:
    _check_admin_secret(settings, x_admin_secret)
    if not settings.mongodb_uri:
        raise HTTPException(status_code=503, detail="MONGODB_NOT_CONFIGURED")
    run_id = await service.start_sync(body)
    background_tasks.add_task(
        _run_all_collections_bg, run_id, body, settings, redis, session_maker
    )
    return SyncStartResponse(run_id=run_id, message="Sync started")


@router.get("/sync/status", response_model=SyncStatusResponse)
async def get_sync_status(
    x_admin_secret: Optional[str] = Header(None),
    service: SyncService = Depends(get_sync_service),
    settings: Settings = Depends(get_settings),
) -> SyncStatusResponse:
    _check_admin_secret(settings, x_admin_secret)
    data = await service.get_status()
    return SyncStatusResponse(**data)


@router.get("/sync/history", response_model=SyncHistoryResponse)
async def get_sync_history(
    page: int = 1,
    page_size: int = 20,
    x_admin_secret: Optional[str] = Header(None),
    service: SyncService = Depends(get_sync_service),
    settings: Settings = Depends(get_settings),
) -> SyncHistoryResponse:
    _check_admin_secret(settings, x_admin_secret)
    data = await service.get_history(page, page_size)
    items = [
        {
            "id": r.id, "run_id": r.run_id,
            "started_at": r.started_at.isoformat(),
            "completed_at": r.completed_at.isoformat() if r.completed_at else None,
            "status": r.status,
            "collections": r.collections or [],
            "total_docs": r.total_docs,
            "inserted": r.inserted,
            "skipped": r.skipped,
            "errors": r.errors,
            "initiated_by": r.initiated_by,
        }
        for r in data["items"]
    ]
    return SyncHistoryResponse(items=items, total=data["total"])


@router.post("/sync/cancel")
async def cancel_sync(
    x_admin_secret: Optional[str] = Header(None),
    service: SyncService = Depends(get_sync_service),
    settings: Settings = Depends(get_settings),
) -> dict:
    _check_admin_secret(settings, x_admin_secret)
    await service.cancel()
    return {"ok": True}


@router.post("/sync/retry/{run_id}", response_model=SyncStartResponse, status_code=202)
async def retry_sync(
    run_id: str,
    background_tasks: BackgroundTasks,
    x_admin_secret: Optional[str] = Header(None),
    service: SyncService = Depends(get_sync_service),
    settings: Settings = Depends(get_settings),
    redis: aioredis.Redis = Depends(get_redis),
    session_maker: async_sessionmaker = Depends(get_session_maker),
) -> SyncStartResponse:
    _check_admin_secret(settings, x_admin_secret)
    if not settings.mongodb_uri:
        raise HTTPException(status_code=503, detail="MONGODB_NOT_CONFIGURED")
    await set_current_run(redis, run_id)
    body = SyncStartRequest()
    background_tasks.add_task(
        _run_all_collections_bg, run_id, body, settings, redis, session_maker
    )
    return SyncStartResponse(run_id=run_id, message="Retry started from checkpoint")


# ── Work CRUD ────────────────────────────────────────────────────────────────


async def _clear_vote_objects_cache(redis: aioredis.Redis) -> None:
    """work/voteable/候选变更后失效 vote-objects 与 autocomplete。

    SCAN 前缀删除（不再用 KEYS，避免阻塞 Redis）。
    """
    await invalidate_prefix(redis, "vote_objects:")
    await invalidate_prefix(redis, "autocomplete:")


async def _clear_nominations_cache(redis: aioredis.Redis) -> None:
    """提名审核后失效公开的「已通过提名」列表。"""
    await invalidate_prefix(redis, "nominations:")


# ── 缓存管理（管理台手动刷新，B-…）────────────────────────────────────────
# 白名单 scope → 固定前缀，绝不接受前端传任意 pattern（防误删/清库）。
# 注意：result:* 是计票产物，由 POST /admin/compute-results 重建，不在此列。
_CACHE_SCOPES: dict[str, list[str]] = {
    "vote_objects": ["vote_objects:"],
    "questionnaire": ["questionnaire:"],
    "autocomplete": ["autocomplete:"],
    "nominations": ["nominations:"],
}


@router.get("/cache/stats")
async def cache_stats(
    redis: aioredis.Redis = Depends(get_redis),
) -> dict:
    """各 scope 当前缓存键数量（管理台展示用）。"""
    counts: dict[str, int] = {}
    for scope, prefixes in _CACHE_SCOPES.items():
        n = 0
        for prefix in prefixes:
            async for _ in redis.scan_iter(match=f"{prefix}*", count=500):
                n += 1
        counts[scope] = n
    return {"counts": counts, "scopes": sorted(_CACHE_SCOPES)}


@router.post("/cache/flush")
async def flush_cache(
    body: Optional[dict] = None,
    redis: aioredis.Redis = Depends(get_redis),
) -> dict:
    """手动失效缓存。

    body: {"scope": "all" | "vote_objects" | "questionnaire"
                     | "autocomplete" | "nominations"}
    """
    scope = (body or {}).get("scope", "all")
    if scope == "all":
        prefixes = [p for ps in _CACHE_SCOPES.values() for p in ps]
    elif scope in _CACHE_SCOPES:
        prefixes = _CACHE_SCOPES[scope]
    else:
        raise HTTPException(status_code=422, detail="UNKNOWN_CACHE_SCOPE")
    deleted = {prefix: await invalidate_prefix(redis, prefix) for prefix in prefixes}
    return {
        "ok": True,
        "scope": scope,
        "deleted": deleted,
        "total": sum(deleted.values()),
    }


@router.get("/works")
async def list_works(
    q: Optional[str] = None,
    type: Optional[str] = None,
    page: int = 1,
    page_size: int = 50,
    session: AsyncSession = Depends(get_db_session),
) -> dict:
    svc = WorkService(session)
    return await svc.list_works(q=q, wtype=type, page=page, page_size=page_size)


@router.post("/works")
async def create_work(
    body: dict,
    session: AsyncSession = Depends(get_db_session),
    redis: aioredis.Redis = Depends(get_redis),
) -> dict:
    name = (body.get("name") or "").strip()
    wtype = (body.get("type") or "").strip()
    if not name:
        raise HTTPException(status_code=422, detail="name is required")
    try:
        image_url = clean_work_image_url(body.get("image_url"))
    except ValueError as e:
        raise HTTPException(status_code=422, detail=str(e))
    svc = WorkService(session)
    try:
        result = await svc.create_work(name, wtype, image_url)
        await session.commit()
        await _clear_vote_objects_cache(redis)
        return result
    except ValueError as e:
        raise HTTPException(status_code=409, detail=str(e))


@router.post("/works/import", response_model=WorkImportResponse)
async def import_works(
    body: WorkImportRequest,
    session: AsyncSession = Depends(get_db_session),
    redis: aioredis.Redis = Depends(get_redis),
) -> WorkImportResponse:
    report = await WorkService(session).import_works(
        body.format, body.content, body.dry_run,
    )
    if report.applied and (report.create or report.update):
        await _clear_vote_objects_cache(redis)
    return report


@router.post("/works/{work_id}")
async def update_work(
    work_id: int,
    body: dict,
    session: AsyncSession = Depends(get_db_session),
    redis: aioredis.Redis = Depends(get_redis),
) -> dict:
    svc = WorkService(session)
    try:
        image_url = clean_work_image_url(body.get("image_url"))
        await svc.update_work(
            work_id, body.get("name"), body.get("type"),
            image_url=image_url, update_cover="image_url" in body,
        )
        await session.commit()
        await _clear_vote_objects_cache(redis)
        return {"ok": True}
    except LookupError:
        raise HTTPException(status_code=404, detail="NOT_FOUND")
    except ValueError as e:
        raise HTTPException(status_code=422, detail=str(e))


@router.delete("/works/{work_id}")
async def delete_work(
    work_id: int,
    session: AsyncSession = Depends(get_db_session),
    redis: aioredis.Redis = Depends(get_redis),
) -> dict:
    svc = WorkService(session)
    try:
        await svc.delete_work(work_id)
        await _clear_vote_objects_cache(redis)
        return {"ok": True}
    except LookupError:
        raise HTTPException(status_code=404, detail="NOT_FOUND")
    except ValueError as e:
        raise HTTPException(status_code=409, detail=str(e))


# ── Voteable import (统一导入通道) ──────────────────────────────────────────


@router.post("/voteables/import")
async def import_voteables(
    body: dict,
    session: AsyncSession = Depends(get_db_session),
    redis: aioredis.Redis = Depends(get_redis),
) -> dict:
    category = body.get("category")
    if category not in ("character", "music"):
        raise HTTPException(
            status_code=422, detail="category must be character|music"
        )
    dry_run = bool(body.get("dry_run", True))
    svc = VoteableImportService(session)
    try:
        result = await svc.run(
            category, body.get("vote_year"), body.get("format", "json"),
            body.get("content", ""), dry_run,
        )
    except ValueError as e:
        raise HTTPException(status_code=409, detail=str(e))
    if "parse_error" in result:
        raise HTTPException(status_code=400, detail=result["parse_error"])
    if not dry_run:
        # 只在真正写库后才需要让 vote-objects 缓存失效,与 create_work 同款。
        await _clear_vote_objects_cache(redis)
    return result


# ── Voteable 列表/编辑(B-057①,work 统一设计稿 §4.6) ────────────────────


def _voteable_model(category: str | None):
    from src.db_model.voteable import VoteableCharacter, VoteableMusic

    model = {"character": VoteableCharacter, "music": VoteableMusic}.get(
        category or ""
    )
    if model is None:
        raise HTTPException(
            status_code=422, detail="category must be character|music"
        )
    return model


@router.get("/voteables")
async def list_voteables(
    category: str,
    q: str | None = None,
    page: int = 1,
    page_size: int = 50,
    session: AsyncSession = Depends(get_db_session),
) -> dict:
    """voteable 列表(联 work 出 workId/workName/workType,admin 编辑用)。"""
    from sqlalchemy import func as sqlfunc
    from sqlalchemy import select

    from src.db_model.work import Work

    model = _voteable_model(category)
    base = select(model, Work.name, Work.type).outerjoin(
        Work, model.work_id == Work.id
    )
    if q:
        base = base.where(model.name.ilike(f"%{q}%"))
    total = (await session.execute(
        select(sqlfunc.count()).select_from(base.subquery())
    )).scalar_one()
    rows = (await session.execute(
        base.order_by(model.id)
        .offset((max(page, 1) - 1) * page_size)
        .limit(page_size)
    )).all()
    items = []
    for v, work_name, work_type in rows:
        item = {
            "id": v.id,
            "name": v.name,
            "nameJp": v.name_jp,
            "type": v.type,
            "firstAppearance": v.first_appearance,
            "oldId": v.old_id,
            "workId": v.work_id,
            "workName": work_name,
            "workType": work_type,
            # 资源类字段（前端统一加载 / 管理台编辑）
            "imageUrl": v.image_url,
            "aliases": v.aliases or [],
        }
        if category == "character":
            item["representativeColor"] = v.representative_color
            item["appearanceOrder"] = v.appearance_order
        if category == "music":
            item["musicUrl"] = v.music_url
            item["include"] = v.include or []
        items.append(item)
    return {"items": items, "total": total}


@router.post("/voteables/{voteable_id}")
async def update_voteable_work(
    voteable_id: int,
    body: dict,
    session: AsyncSession = Depends(get_db_session),
    redis: aioredis.Redis = Depends(get_redis),
) -> dict:
    """编辑 voteable 的 work 归属(设计稿 §4.6 的缺失入口)。

    body: {"category": "character"|"music", "work_id": int|null}。
    work_id 为 null = 清空归属;指向不存在的 work → 409。
    """
    from sqlalchemy import select

    from src.db_model.work import Work

    model = _voteable_model(body.get("category"))
    row = (await session.execute(
        select(model).where(model.id == voteable_id)
    )).scalar_one_or_none()
    if row is None:
        raise HTTPException(status_code=404, detail="NOT_FOUND")
    work_id = body.get("work_id")
    if work_id is not None:
        work = await session.get(Work, int(work_id))
        if work is None:
            raise HTTPException(status_code=409, detail="WORK_NOT_FOUND")
        row.work_id = int(work_id)
    else:
        row.work_id = None
    await session.commit()
    # vote-objects 公开接口按 work 出 filterMeta,归属变更后必须失效缓存
    await _clear_vote_objects_cache(redis)
    return {"ok": True}


def _clean_optional_url(value: Optional[str], field: str) -> Optional[str]:
    """空串=清空(None)；非 http(s) 或超长 → 422。"""
    if value is None:
        return None
    text = str(value).strip()
    if not text:
        return None
    if not text.startswith(("http://", "https://")):
        raise HTTPException(status_code=422, detail=f"INVALID_URL:{field}")
    if len(text) > 2048:
        raise HTTPException(status_code=422, detail=f"URL_TOO_LONG:{field}")
    return text


def _clean_str_list(value: Optional[list[str]], cap: int = 100) -> list[str]:
    """去空/去重保序，限制长度，防止超长 JSON 灌库。"""
    if not value:
        return []
    seen: set[str] = set()
    out: list[str] = []
    for raw in value:
        text = str(raw).strip()
        if not text or text in seen:
            continue
        seen.add(text)
        out.append(text)
        if len(out) >= cap:
            break
    return out


@router.put("/voteables/{voteable_id}/resources")
async def update_voteable_resources(
    voteable_id: int,
    body: VoteableResourceUpdate,
    session: AsyncSession = Depends(get_db_session),
    redis: aioredis.Redis = Depends(get_redis),
) -> dict:
    """编辑 voteable 的资源类字段、角色代表色和作品内出场序号。

    部分更新：只改请求里显式出现的字段；空串 → 清空为 NULL/[]。
    character 忽略 music_url / include。写后清 vote-objects 缓存。
    """
    from sqlalchemy import select

    model = _voteable_model(body.category)
    row = (await session.execute(
        select(model).where(model.id == voteable_id)
    )).scalar_one_or_none()
    if row is None:
        raise HTTPException(status_code=404, detail="NOT_FOUND")

    provided = body.model_dump(exclude_unset=True)
    if "image_url" in provided:
        row.image_url = _clean_optional_url(provided["image_url"], "image_url")
    if "aliases" in provided:
        row.aliases = _clean_str_list(provided["aliases"])
    if body.category == "character" and "appearance_order" in provided:
        row.appearance_order = provided["appearance_order"]
    if body.category == "character" and "representative_color" in provided:
        try:
            row.representative_color = normalize_representative_color(
                provided["representative_color"]
            )
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
    if body.category == "music":
        if "music_url" in provided:
            row.music_url = _clean_optional_url(
                provided["music_url"], "music_url"
            )
        if "include" in provided:
            row.include = _clean_str_list(provided["include"], cap=50)

    await session.commit()
    await _clear_vote_objects_cache(redis)
    return {"ok": True}
