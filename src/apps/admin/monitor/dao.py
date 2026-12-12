"""管理端安全监控：原票、按届操作信号与账号复核。"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Optional, cast

from sqlalchemy import Date, case, func, or_, select, union_all
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.sql.selectable import Subquery

from src.apps.admin.disposition import AdminPrincipal, SHARED_ADMIN, commit_disposition
from src.apps.admin.monitor.events import event_features, ua_flags
from src.apps.admin.monitor.scoring import (
    QUESTIONNAIRE_FAST_MS, REJECTION_MIN_COUNT,
    INSTANT_VOTE_SECONDS,
    AccountFeatures,
)
from src.common.config import get_settings
from src.db_model.raw_submit import (
    RawCharacterSubmit,
    RawCPSubmit,
    RawDojinSubmit,
    RawMusicSubmit,
)
from src.db_model.security_event import SecurityEvent
from src.db_model.user import User

# 四类原票的统计口径不混入问卷和重试事件。
RawVote = RawCharacterSubmit | RawMusicSubmit | RawCPSubmit | RawDojinSubmit
CATEGORY_MODELS: dict[str, type[RawVote]] = {
    "character": RawCharacterSubmit,
    "music": RawMusicSubmit,
    "cp": RawCPSubmit,
    "dojin": RawDojinSubmit,
}
_MODELS = tuple(CATEGORY_MODELS.values())


class MonitorDAO:
    def __init__(self, session: AsyncSession, vote_year: int | None = None):
        self.session = session
        self.vote_year = get_settings().vote_year if vote_year is None else vote_year

    # ── 概览 ────────────────────────────────────────────────────────────────
    async def category_totals(self) -> dict[str, int]:
        out: dict[str, int] = {}
        for name, model in CATEGORY_MODELS.items():
            stmt = select(func.count(func.distinct(model.vote_id))).where(
                model.vote_year == self.vote_year
            )
            out[name] = (await self.session.execute(stmt)).scalar_one()
        return out

    async def distinct_ip_count(self) -> int:
        sub = union_all(*[
            select(m.user_ip.label("ip")).where(m.vote_year == self.vote_year)
            for m in _MODELS
        ]).subquery()
        stmt = select(func.count(func.distinct(sub.c.ip)))
        return (await self.session.execute(stmt)).scalar_one()

    async def distinct_device_count(self) -> int:
        sub = union_all(*[
            select(m.additional_fingreprint.label("dev")).where(
                m.vote_year == self.vote_year
            )
            for m in _MODELS
        ]).subquery()
        stmt = select(func.count(func.distinct(sub.c.dev))).where(
            sub.c.dev.isnot(None)
        )
        return (await self.session.execute(stmt)).scalar_one()

    async def submissions_by_day(self) -> list[dict]:
        sub = union_all(*[
            select(m.created_at.label("ts")).where(m.vote_year == self.vote_year)
            for m in _MODELS
        ]).subquery()
        # func.date(...)(不是 SQL CAST)在 Postgres/SQLite 都编译为 date(...):
        # Postgres 的 date(timestamp) 是标准日期函数;SQLite 的 CAST(ts AS DATE) 会走数值
        # 亲和性把日期字符串截成整数(如 2026-07-17 -> 2026),date(ts) 才是两侧都对的写法。
        day = func.date(sub.c.ts, type_=Date).label("day")
        stmt = select(day, func.count().label("n")).group_by(day).order_by(day)
        rows = (await self.session.execute(stmt)).all()
        return [{"date": str(r.day), "count": r.n} for r in rows]

    # ── 聚类 ────────────────────────────────────────────────────────────────
    def _group_rows(self, kind: str) -> Subquery:
        if kind == "ip_prefix":
            return (
                select(
                    SecurityEvent.ip_prefix.label("key"),
                    SecurityEvent.user_id.label("vote_id"),
                )
                .where(
                    SecurityEvent.vote_year == self.vote_year,
                    SecurityEvent.user_id.is_not(None),
                    SecurityEvent.ip_prefix.is_not(None),
                )
                .subquery()
            )
        col = {"ip": "user_ip", "device": "additional_fingreprint"}[kind]
        return union_all(*[
            select(getattr(m, col).label("key"), m.vote_id.label("vote_id"))
            .where(m.vote_year == self.vote_year)
            for m in _MODELS
        ]).subquery()

    async def _groups(self, kind: str, min_size: int, limit: int) -> list[dict]:
        sub = self._group_rows(kind)
        cnt = func.count(func.distinct(sub.c.vote_id)).label("voter_count")
        stmt = select(sub.c.key, cnt).where(sub.c.key.is_not(None))
        if kind == "ip":
            stmt = stmt.where(sub.c.key != "<unknown>")
        stmt = (stmt.group_by(sub.c.key).having(cnt >= min_size)
                .order_by(cnt.desc(), sub.c.key).limit(limit))
        return [dict(row) for row in (await self.session.execute(stmt)).mappings()]

    async def ip_groups(self, min_size: int, limit: int) -> list[dict]:
        return await self._groups("ip", min_size, limit)

    async def device_groups(self, min_size: int, limit: int) -> list[dict]:
        return await self._groups("device", min_size, limit)

    async def ip_prefix_groups(self, min_size: int, limit: int) -> list[dict]:
        return await self._groups("ip_prefix", min_size, limit)

    async def group_members(self, kind: str, key: str) -> list[str]:
        sub = self._group_rows(kind)
        stmt = (
            select(sub.c.vote_id)
            .where(sub.c.key == key)
            .distinct()
            .order_by(sub.c.vote_id)
        )
        return list(await self.session.scalars(stmt))

    # ── 投票浏览器(单类别过滤 + 分页)──────────────────────────────────────
    async def list_votes(
        self,
        category: str,
        vote_id: Optional[str],
        user_ip: Optional[str],
        device: Optional[str],
        invalidated: Optional[bool],
        page: int,
        page_size: int,
    ) -> tuple[list[dict], int]:
        model = CATEGORY_MODELS[category]  # KeyError → 调用方(router)先校验
        conds = [model.vote_year == self.vote_year]
        if vote_id:
            conds.append(model.vote_id == vote_id)
        if user_ip:
            conds.append(model.user_ip == user_ip)
        if device:
            conds.append(model.additional_fingreprint == device)
        if invalidated is not None:
            conds.append(model.invalidated.is_(invalidated))

        total = (await self.session.execute(
            select(func.count()).select_from(model).where(*conds)
        )).scalar_one()

        stmt = (
            select(
                model.id, model.vote_id, model.user_ip,
                model.additional_fingreprint.label("device"), model.fill_duration_ms,
                model.client_env, model.attempt, model.invalidated, model.created_at,
            )
            .where(*conds)
            .order_by(model.created_at.desc())
            .offset((page - 1) * page_size)
            .limit(page_size)
        )
        rows = [
            {
                **r,
                "created_at": r["created_at"].isoformat() if r["created_at"] else None,
            }
            for r in (await self.session.execute(stmt)).mappings()
        ]
        return rows, total

    # ── 单账号钻取 ─────────────────────────────────────────────────────────
    async def account_review(self, vote_id: str) -> dict | None:
        from src.db_model.voter_review import VoterReview

        stmt = select(
            VoterReview.status,
            VoterReview.note,
            VoterReview.updated_at,
            VoterReview.actor_id,
        ).where(
            VoterReview.user_id == vote_id,
            VoterReview.vote_year == self.vote_year,
        )
        row = (await self.session.execute(stmt)).mappings().one_or_none()
        return {**row, "updated_at": row["updated_at"].isoformat()} if row else None

    async def account_votes(self, vote_id: str) -> dict:
        out: dict[str, list] = {}
        for name, model in CATEGORY_MODELS.items():
            stmt = select(model).where(
                model.vote_year == self.vote_year, model.vote_id == vote_id,
            ).order_by(
                model.created_at.desc()
            )
            objs = (await self.session.execute(stmt)).scalars().all()
            out[name] = [self._row_full(name, o) for o in objs]
        return out

    @staticmethod
    def _row_full(category: str, o) -> dict:
        return {
            "id": o.id,
            "user_ip": o.user_ip,
            "device": o.additional_fingreprint,
            "fill_duration_ms": o.fill_duration_ms,
            "client_env": o.client_env,
            "attempt": o.attempt,
            "invalidated": o.invalidated,
            "created_at": o.created_at.isoformat() if o.created_at else None,
            "payload": o.payload,
        }

    # ── 可疑打分:候选集 + 特征装配 ─────────────────────────────────────────
    async def candidate_vote_ids(
        self, cluster_min: int, fast_fill_ms: int, cap: int
    ) -> list[str]:
        return [vid for vid, _ in await self.candidate_features(
            cluster_min, fast_fill_ms, cap=cap
        )]

    async def candidate_features(
        self, cluster_min: int, fast_fill_ms: int, *, cap: int | None = None,
    ) -> list[tuple[str, AccountFeatures]]:
        """跨类别聚合全部已启用信号，仅返回需要评分的候选。"""
        return await self._account_feature_rows(
            cluster_min=cluster_min, fast_fill_ms=fast_fill_ms, cap=cap
        )

    async def account_features(self, vote_id: str) -> AccountFeatures:
        rows = await self._account_feature_rows(vote_id=vote_id)
        if rows:
            return rows[0][1]
        return AccountFeatures(None, False, False, None, 0, 0, False, has_votes=False)

    async def _account_feature_rows(
        self, *, cluster_min: int = 0, fast_fill_ms: int = 0,
        vote_id: str | None = None, cap: int | None = None,
    ) -> list[tuple[str, AccountFeatures]]:
        sqlite = self.session.get_bind().dialect.name == "sqlite"

        def raw_rows(model):
            has_ua, scripted = ua_flags(model.client_env, sqlite)
            return select(
                model.vote_id.label("vote_id"),
                model.created_at.label("ts"),
                model.fill_duration_ms.label("fill"),
                model.user_ip.label("ip"),
                model.additional_fingreprint.label("dev"),
                case((has_ua, 1), else_=0).label("has_env"),
                case((scripted, 1), else_=0).label("scripted"),
            ).where(model.vote_year == self.vote_year)

        raw = union_all(*(raw_rows(m) for m in _MODELS)).cte("monitor_raw")

        def group_sizes(key, *, exclude_unknown: bool = False):
            conditions = [key.isnot(None)]
            if exclude_unknown:
                conditions.append(key != "<unknown>")
            return select(
                key.label("key"),
                func.count(func.distinct(raw.c.vote_id)).label("size"),
            ).where(*conditions).group_by(key).subquery()

        ips = group_sizes(raw.c.ip, exclude_unknown=True)
        devices = group_sizes(raw.c.dev)
        accounts = select(
            raw.c.vote_id,
            func.min(raw.c.ts).label("first_vote"),
            func.min(raw.c.fill).label("min_fill"),
            func.max(raw.c.has_env).label("has_env"),
            func.max(raw.c.scripted).label("scripted"),
            func.coalesce(func.max(ips.c.size), 0).label("ip_size"),
            func.coalesce(func.max(devices.c.size), 0).label("device_size"),
        ).select_from(
            raw.outerjoin(ips, raw.c.ip == ips.c.key)
            .outerjoin(devices, raw.c.dev == devices.c.key)
        ).group_by(raw.c.vote_id).cte("monitor_ballots")
        events = event_features(self.vote_year, sqlite)
        # Union account keys before joining aggregates: questionnaire-only users
        # must be visible and retries must not multiply raw ballot counts.
        ids = select(accounts.c.vote_id).union(select(events.c.vote_id)).subquery()
        stmt = select(
            ids.c.vote_id,
            accounts.c.first_vote,
            accounts.c.min_fill,
            accounts.c.has_env,
            accounts.c.scripted,
            accounts.c.ip_size,
            accounts.c.device_size,
            User.register_date,
            events.c.paper_fill,
            events.c.paper_env,
            events.c.paper_scripted,
            events.c.recent_rejections,
        ).select_from(
            ids.outerjoin(accounts, ids.c.vote_id == accounts.c.vote_id)
            .outerjoin(events, ids.c.vote_id == events.c.vote_id)
            .outerjoin(User, ids.c.vote_id == User.id)
        )
        if vote_id is not None:
            stmt = stmt.where(ids.c.vote_id == vote_id)
        else:
            if sqlite:
                # SQLite 日期函数只保留毫秒精度；扩大预筛范围以避免
                # 阈值附近误漏，最终评分使用 Python 的准确时间差。
                instant = (
                    (func.julianday(accounts.c.first_vote)
                     - func.julianday(User.register_date)) * 86400
                    < INSTANT_VOTE_SECONDS + 0.002
                )
            else:
                instant = (
                    accounts.c.first_vote
                    < User.register_date + timedelta(seconds=INSTANT_VOTE_SECONDS)
                )
            stmt = stmt.where(or_(
                accounts.c.min_fill < fast_fill_ms,
                accounts.c.has_env == 0,
                accounts.c.scripted == 1,
                instant,
                accounts.c.ip_size >= cluster_min,
                accounts.c.device_size >= cluster_min,
                events.c.paper_fill < QUESTIONNAIRE_FAST_MS,
                events.c.paper_env == 0,
                events.c.paper_scripted == 1,
                events.c.recent_rejections >= REJECTION_MIN_COUNT,
            ))
        stmt = stmt.order_by(ids.c.vote_id)
        if cap is not None:
            stmt = stmt.limit(cap)

        output = []
        for row in (await self.session.execute(stmt)).all():
            seconds = None
            if row.register_date is not None and row.first_vote is not None:
                seconds = (row.first_vote - row.register_date).total_seconds()
            output.append(
                (
                    row.vote_id,
                    AccountFeatures(
                        min_fill_duration_ms=row.min_fill,
                        has_client_env=bool(row.has_env),
                        ua_is_scripted=bool(row.scripted),
                        seconds_register_to_first_vote=seconds,
                        max_ip_group_size=row.ip_size or 0,
                        max_device_group_size=row.device_size or 0,
                        has_votes=row.has_env is not None,
                        questionnaire_min_fill_ms=row.paper_fill,
                        questionnaire_has_env=(
                            bool(row.paper_env) if row.paper_env is not None else None
                        ),
                        questionnaire_scripted=bool(row.paper_scripted),
                        recent_rejections=row.recent_rejections or 0,
                        has_duplicate_payload=False,  # 尚未启用。
                    ),
                )
            )
        return output

    # ── 处置动作（更新标记，不触发重新计票）──────────────────────────────────
    async def set_invalidated(
        self,
        category: str,
        row_id: int,
        value: bool,
        *,
        actor: AdminPrincipal = SHARED_ADMIN,
    ) -> bool:
        model = CATEGORY_MODELS[category]
        stmt = select(model).where(
            model.vote_year == self.vote_year, model.id == row_id
        )
        obj = cast(RawVote | None, await self.session.scalar(
            stmt.with_for_update().execution_options(populate_existing=True)
        ))
        if obj is None:
            return False
        previous = obj.invalidated
        obj.invalidated = value
        await commit_disposition(
            self.session,
            actor,
            action="invalidate" if value else "restore",
            year=self.vote_year,
            target_type=model.__tablename__,
            target_id=str(row_id),
            before={"invalidated": previous},
            after={
                "user_id": obj.vote_id,
                "invalidated": value,
                "attempt": obj.attempt,
            },
            revisions={self.vote_year} if previous != value else set(),
        )
        return True

    async def upsert_review(
        self,
        user_id: str,
        status: str,
        note: str,
        *,
        actor: AdminPrincipal = SHARED_ADMIN,
    ) -> None:
        from src.db_model.voter_review import VoterReview

        await self.session.scalar(
            select(User.id).where(User.id == user_id).with_for_update()
        )
        obj = await self.session.get(VoterReview, (self.vote_year, user_id),
                                     with_for_update=True, populate_existing=True)
        before = {"status": obj.status, "note": obj.note} if obj else None
        if obj is None:
            obj = VoterReview(vote_year=self.vote_year, user_id=user_id)
            self.session.add(obj)
        obj.status = status
        obj.note = note
        obj.updated_at = datetime.now(UTC)
        obj.actor_id = actor.actor_id
        await commit_disposition(
            self.session, actor, action="review", year=self.vote_year,
            target_type="voter_review", target_id=user_id, before=before,
            after={"status": status, "note": note}, note=note, revisions=set(),
        )
