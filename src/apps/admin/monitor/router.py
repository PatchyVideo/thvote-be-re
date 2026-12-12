"""管理端安全监控 REST 端点(B-049)。挂在 /api/v1/admin/monitor,require_admin 守卫。"""

from __future__ import annotations

from typing import Optional

import redis.asyncio as aioredis
from fastapi import APIRouter, Depends, HTTPException, Query
from sqlalchemy.ext.asyncio import AsyncSession

from src.apps.admin.deps import AdminPrincipal, require_admin
from src.apps.admin.disposition import audit_page, set_exclusion
from src.apps.admin.monitor.dao import CATEGORY_MODELS, MonitorDAO
from src.apps.admin.monitor.schemas import (
    AccountDetail,
    ActionResult,
    AdminAuditItem,
    AuditPage,
    ExclusionRequest,
    SnapshotStatus,
    GroupsResponse,
    OverviewResponse,
    ReviewRequest,
    SuspectsResponse,
    VotesPage,
)
from src.apps.admin.monitor.service import MonitorService
from src.common.cache import invalidate_prefix
from src.common.config import Settings, get_settings
from src.common.database import get_db_session
from src.common.redis import get_redis

monitor_router = APIRouter(
    prefix="/admin/monitor",
    tags=["admin-monitor"],
    dependencies=[Depends(require_admin)],
)


def _service(
    session: AsyncSession = Depends(get_db_session),
    redis: aioredis.Redis = Depends(get_redis),
    settings: Settings = Depends(get_settings),
) -> MonitorService:
    return MonitorService(session, redis, settings)


@monitor_router.get("/overview", response_model=OverviewResponse)
async def overview(svc: MonitorService = Depends(_service)) -> OverviewResponse:
    return await svc.overview()


@monitor_router.get("/snapshot-status", response_model=SnapshotStatus)
async def snapshot_status(
    vote_year: int | None = Query(None, gt=0),
    svc: MonitorService = Depends(_service),
) -> SnapshotStatus:
    return await svc.snapshot_status(vote_year or svc.settings.vote_year)


@monitor_router.get("/audit-logs", response_model=AuditPage)
async def audit_logs(
    vote_year: int | None = Query(None, gt=0),
    target_type: str | None = None, target_id: str | None = None,
    action: str | None = None, user_id: str | None = None,
    page: int = Query(1, ge=1), page_size: int = Query(50, ge=1, le=200),
    session: AsyncSession = Depends(get_db_session),
) -> AuditPage:
    rows, total = await audit_page(
        session, page=page, page_size=page_size, vote_year=vote_year, user_id=user_id,
        target_type=target_type, target_id=target_id, action=action,
    )
    return AuditPage(items=[AdminAuditItem.model_validate(row) for row in rows],
                     total=total, page=page, page_size=page_size)


@monitor_router.get("/groups", response_model=GroupsResponse)
async def groups(
    kind: str = Query("ip", pattern="^(ip|device|ip_prefix)$"),
    min_size: int = Query(2, ge=1),
    limit: int = Query(100, ge=1, le=1000),
    svc: MonitorService = Depends(_service),
) -> GroupsResponse:
    return await svc.groups(kind, min_size, limit)


@monitor_router.get("/groups/{kind}/{key:path}/members", response_model=list[str])
async def group_members(
    kind: str, key: str, session: AsyncSession = Depends(get_db_session)
) -> list[str]:
    if kind not in ("ip", "device", "ip_prefix"):
        raise HTTPException(status_code=422, detail="kind must be ip|device|ip_prefix")
    return await MonitorDAO(session).group_members(kind, key)


@monitor_router.get("/suspects", response_model=SuspectsResponse)
async def suspects(
    page: int = Query(1, ge=1),
    page_size: int = Query(50, ge=1, le=200),
    svc: MonitorService = Depends(_service),
) -> SuspectsResponse:
    return await svc.suspects(page, page_size)


@monitor_router.get("/votes", response_model=VotesPage)
async def votes(
    category: str = Query(...),
    vote_id: Optional[str] = None,
    user_ip: Optional[str] = None,
    device: Optional[str] = None,
    invalidated: Optional[bool] = None,
    page: int = Query(1, ge=1),
    page_size: int = Query(50, ge=1, le=200),
    svc: MonitorService = Depends(_service),
) -> VotesPage:
    if category not in CATEGORY_MODELS:
        raise HTTPException(
            status_code=422,
            detail=f"category must be one of {list(CATEGORY_MODELS)}",
        )
    return await svc.list_votes(
        category, vote_id, user_ip, device, invalidated, page, page_size
    )


@monitor_router.get("/account/{vote_id}", response_model=AccountDetail)
async def account(
    vote_id: str,
    vote_year: int | None = Query(None, gt=0),
    event_page: int = Query(1, ge=1),
    event_page_size: int = Query(30, ge=1, le=100),
    svc: MonitorService = Depends(_service),
) -> AccountDetail:
    return await svc.account(vote_id, event_page, event_page_size, vote_year)


# ── 处置动作（更新标记，重新计票后生效）────────────────────────────────────

_INVALIDATE_NOTE = "已记录；重新计票后将在榜单结果中生效"


async def _set_invalidated(category: str, row_id: int, value: bool,
                           svc: MonitorService, actor: AdminPrincipal) -> ActionResult:
    if category not in CATEGORY_MODELS:
        raise HTTPException(status_code=422, detail="unknown category")
    ok = await svc.dao.set_invalidated(category, row_id, value, actor=actor)
    if not ok:
        raise HTTPException(status_code=404, detail="vote row not found")
    if category == "dojin":
        await invalidate_prefix(svc.redis, "nominations:approved:")
    return ActionResult(ok=True, detail=_INVALIDATE_NOTE)


@monitor_router.patch(
    "/vote/{category}/{row_id}/invalidate", response_model=ActionResult)
async def invalidate_vote(
    category: str, row_id: int,
    svc: MonitorService = Depends(_service),
    actor: AdminPrincipal = Depends(require_admin),
) -> ActionResult:
    return await _set_invalidated(category, row_id, True, svc, actor)


@monitor_router.patch(
    "/vote/{category}/{row_id}/restore", response_model=ActionResult)
async def restore_vote(
    category: str, row_id: int,
    svc: MonitorService = Depends(_service),
    actor: AdminPrincipal = Depends(require_admin),
) -> ActionResult:
    return await _set_invalidated(category, row_id, False, svc, actor)


@monitor_router.patch("/account/{vote_id}/review", response_model=ActionResult)
async def review_account(
    vote_id: str, body: ReviewRequest,
    actor: AdminPrincipal = Depends(require_admin),
    svc: MonitorService = Depends(_service),
) -> ActionResult:
    await MonitorDAO(
        svc.dao.session, body.vote_year or svc.settings.vote_year
    ).upsert_review(
        vote_id,
        body.status,
        body.note,
        actor=actor,
    )
    return ActionResult(ok=True, detail="review recorded")


@monitor_router.patch("/account/{vote_id}/exclusion", response_model=ActionResult)
async def change_exclusion(
    vote_id: str, body: ExclusionRequest,
    actor: AdminPrincipal = Depends(require_admin),
    svc: MonitorService = Depends(_service),
) -> ActionResult:
    year = body.vote_year or svc.settings.vote_year
    if not await set_exclusion(
        svc.dao.session,
        actor,
        year,
        vote_id,
        body.excluded,
        body.reason_code,
        body.note,
    ):
        raise HTTPException(status_code=404, detail="USER_NOT_FOUND")
    await invalidate_prefix(svc.redis, f"nominations:approved:{year}:")
    return ActionResult(ok=True, detail=_INVALIDATE_NOTE)
