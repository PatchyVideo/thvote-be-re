"""监控编排 + 轻缓存(B-049)。贵的聚合(概览/分组/可疑名单)缓存 60s;
按需实时算,数据陈旧 60s 对监控可接受。可疑名单仅对聚合命中已启用信号的候选打分。
"""

from __future__ import annotations

import json
import logging

import redis.asyncio as aioredis
from redis.exceptions import RedisError
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from src.apps.admin.monitor.dao import MonitorDAO
from src.apps.admin.monitor.events import account_activity, questionnaire_overview
from src.apps.admin.monitor.schemas import (
    AccountDetail,
    ExclusionState,
    SnapshotStatus,
    GroupItem,
    GroupsResponse,
    OverviewResponse,
    SuspectItem,
    SuspectsResponse,
    VoteRow,
    VotesPage,
)
from src.apps.admin.monitor.scoring import (
    CLUSTER_MIN_SIZE,
    FAST_FILL_MS,
    score_account,
)
from src.common.config import Settings
from src.db_model.disposition import ResultDispositionRevision, VoterExclusion

_logger = logging.getLogger(__name__)

_CACHE_TTL = 60


class MonitorService:
    def __init__(self, session: AsyncSession, redis: aioredis.Redis,
                 settings: Settings):
        self.dao = MonitorDAO(session, settings.vote_year)
        self.redis = redis
        self.settings = settings

    async def _cached(self, key: str, compute):
        key = f"{key}:{self.dao.vote_year}"
        try:
            raw = await self.redis.get(key)
            if raw:
                return json.loads(raw)
        except Exception:  # 缓存不可用不该拖垮读接口
            _logger.warning("monitor cache read failed for %s", key)
        value = await compute()
        try:
            await self.redis.set(key, json.dumps(value), ex=_CACHE_TTL)
        except Exception:
            _logger.warning("monitor cache write failed for %s", key)
        return value

    async def overview(self) -> OverviewResponse:
        async def _compute():
            return {
                **await questionnaire_overview(self.dao.session, self.dao.vote_year),
                "category_totals": await self.dao.category_totals(),
                "distinct_ips": await self.dao.distinct_ip_count(),
                "distinct_devices": await self.dao.distinct_device_count(),
                "submissions_by_day": await self.dao.submissions_by_day(),
            }
        data = await self._cached("admin:monitor:overview:v2", _compute)
        return OverviewResponse(
            **data, snapshot=await self.snapshot_status(self.dao.vote_year)
        )

    async def snapshot_status(self, year: int) -> SnapshotStatus:
        # The expensive overview is cached. These two versions must always be live.
        try:
            version, published = await self.redis.mget(
                f"result:{year}:snapshot_version",
                f"result:{year}:computed_disposition_revision",
            )
        except RedisError:
            _logger.warning("Snapshot metadata unavailable for year %s", year)
            version = published = None
        table = ResultDispositionRevision
        row = (await self.dao.session.execute(
            select(table.revision, table.updated_at).where(table.vote_year == year)
        )).one_or_none()
        current = row.revision if row else 0
        revision = int(published) if version and published is not None else None
        return SnapshotStatus(
            vote_year=year, status="unknown" if revision is None else (
                "synced" if revision == current else "stale"
            ),
            current_revision=current, published_revision=revision,
            last_disposition_at=row.updated_at if row else None,
        )

    async def groups(self, kind: str, min_size: int, limit: int) -> GroupsResponse:
        async def _compute():
            if kind == "ip_prefix":
                items = await self.dao.ip_prefix_groups(min_size, limit)
            elif kind == "device":
                items = await self.dao.device_groups(min_size, limit)
            else:
                items = await self.dao.ip_groups(min_size, limit)
            return items
        key = f"admin:monitor:groups:{kind}:{min_size}:{limit}"
        items = await self._cached(key, _compute)
        return GroupsResponse(
            kind=kind, items=[GroupItem(**i) for i in items]
        )

    async def suspects(self, page: int, page_size: int) -> SuspectsResponse:
        async def _compute():
            candidates = await self.dao.candidate_features(
                CLUSTER_MIN_SIZE, FAST_FILL_MS
            )
            scored = []
            for vid, features in candidates:
                result = score_account(features)
                if result.score > 0:
                    scored.append(
                        {"vote_id": vid, "score": result.score,
                         "reasons": result.reasons}
                    )
            scored.sort(key=lambda s: (-s["score"], s["vote_id"]))
            return {"scored": scored, "truncated": False}

        data = await self._cached("admin:monitor:suspects:v3", _compute)
        scored = data["scored"]
        total = len(scored)
        start = (page - 1) * page_size
        window = scored[start:start + page_size]
        return SuspectsResponse(
            items=[SuspectItem(**s) for s in window],
            total=total, page=page, page_size=page_size,
            truncated=data["truncated"],
        )

    async def list_votes(self, category: str, vote_id, user_ip, device,
                         invalidated, page: int, page_size: int) -> VotesPage:
        rows, total = await self.dao.list_votes(
            category, vote_id, user_ip, device, invalidated, page, page_size
        )
        return VotesPage(items=[VoteRow(**row) for row in rows], total=total,
                         page=page, page_size=page_size)

    async def account(
        self, vote_id: str, event_page: int = 1, event_page_size: int = 30,
        vote_year: int | None = None,
    ) -> AccountDetail:
        dao = MonitorDAO(self.dao.session, vote_year) if vote_year else self.dao
        votes_map = await dao.account_votes(vote_id)
        review = await dao.account_review(vote_id)
        own_ips = sorted({r["user_ip"] for rows in votes_map.values() for r in rows})
        own_devs = sorted({r["device"] for rows in votes_map.values()
                           for r in rows if r["device"]})
        exclusion = await dao.session.get(VoterExclusion, (dao.vote_year, vote_id))
        return AccountDetail(
            vote_year=dao.vote_year,
            exclusion=(
                ExclusionState.model_validate(exclusion)
                if exclusion
                else ExclusionState()
            ),
            **await account_activity(
                dao.session,
                dao.vote_year,
                vote_id,
                event_page,
                event_page_size,
            ),
            vote_id=vote_id,
            votes=votes_map,
            review=review,
            ip_groups=own_ips,
            device_groups=own_devs,
        )
