"""管理端安全监控读侧查询(B-049)。只读 raw_*(路径 A);排除 raw_work(废弃)。

每个聚合都是单表/UNION 上的索引 GROUP BY,取证量级(每表约 5 万行)亚秒。
"""

from __future__ import annotations

from datetime import timedelta
from typing import Optional

from sqlalchemy import Date, case, func, or_, select, union_all
from sqlalchemy.ext.asyncio import AsyncSession

from src.apps.admin.monitor.scoring import (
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
from src.db_model.user import User

# 四类原始投票；V2 答卷由 questionnaire-submissions 管理，不参与设备信号评分。
CATEGORY_MODELS: dict[str, type] = {
    "character": RawCharacterSubmit,
    "music": RawMusicSubmit,
    "cp": RawCPSubmit,
    "dojin": RawDojinSubmit,
}
_MODELS = tuple(CATEGORY_MODELS.values())

_SCRIPTED_UA_MARKERS = ("headless", "phantom", "selenium", "python-requests",
                        "curl", "wget", "httpx", "bot")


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
    async def _groups(self, col_name: str, min_size: int, limit: int) -> list[dict]:
        sub = union_all(*[
            select(
                getattr(m, col_name).label("key"),
                m.vote_id.label("vote_id"),
            ).where(m.vote_year == self.vote_year)
            for m in _MODELS
        ]).subquery()
        cnt = func.count(func.distinct(sub.c.vote_id)).label("voter_count")
        conds = [sub.c.key.isnot(None)]
        if col_name == "user_ip":
            # "<unknown>" 是抓取失败的兜底值(NOT NULL default),不是真实 IP,
            # 混进分组会伪造出一个假的巨型 IP 簇。
            conds.append(sub.c.key != "<unknown>")
        stmt = (
            select(sub.c.key, cnt)
            .where(*conds)
            .group_by(sub.c.key)
            .having(cnt >= min_size)
            .order_by(cnt.desc())
            .limit(limit)
        )
        rows = (await self.session.execute(stmt)).all()
        return [{"key": r.key, "voter_count": r.voter_count} for r in rows]

    async def ip_groups(self, min_size: int, limit: int) -> list[dict]:
        return await self._groups("user_ip", min_size, limit)

    async def device_groups(self, min_size: int, limit: int) -> list[dict]:
        return await self._groups("additional_fingreprint", min_size, limit)

    async def group_members(self, kind: str, key: str) -> list[str]:
        col = "user_ip" if kind == "ip" else "additional_fingreprint"
        sub = union_all(*[
            select(getattr(m, col).label("key"), m.vote_id.label("vote_id"))
            .where(m.vote_year == self.vote_year)
            for m in _MODELS
        ]).subquery()
        stmt = select(func.distinct(sub.c.vote_id)).where(sub.c.key == key)
        return [r[0] for r in (await self.session.execute(stmt)).all()]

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
            select(model)
            .where(*conds)
            .order_by(model.created_at.desc())
            .offset((page - 1) * page_size)
            .limit(page_size)
        )
        objs = (await self.session.execute(stmt)).scalars().all()
        rows = [{
            "id": o.id,
            "vote_id": o.vote_id,
            "user_ip": o.user_ip,
            "device": o.additional_fingreprint,
            "fill_duration_ms": o.fill_duration_ms,
            "client_env": o.client_env,
            "attempt": o.attempt,
            "invalidated": o.invalidated,
            "created_at": o.created_at.isoformat() if o.created_at else None,
        } for o in objs]
        return rows, total

    # ── 单账号钻取 ─────────────────────────────────────────────────────────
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
        return AccountFeatures(None, False, False, None, 0, 0, False)

    async def _account_feature_rows(
        self, *, cluster_min: int = 0, fast_fill_ms: int = 0,
        vote_id: str | None = None, cap: int | None = None,
    ) -> list[tuple[str, AccountFeatures]]:
        sqlite = self.session.get_bind().dialect.name == "sqlite"

        def raw_rows(model):
            ua = model.client_env["ua"].as_string()
            # 仅非空字符串 UA 是有效浏览器环境；兼容历史空值和缺字段。
            ua_type = (
                func.json_type(model.client_env, "$.ua") == "text" if sqlite
                else func.json_typeof(model.client_env["ua"]) == "string"
            )
            valid_ua = case((ua_type, ua), else_="")
            scripted = or_(*[
                func.lower(valid_ua).contains(marker)
                for marker in _SCRIPTED_UA_MARKERS
            ])
            return select(
                model.vote_id.label("vote_id"),
                model.created_at.label("ts"),
                model.fill_duration_ms.label("fill"),
                model.user_ip.label("ip"),
                model.additional_fingreprint.label("dev"),
                case((valid_ua != "", 1), else_=0).label("has_env"),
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
        ).group_by(raw.c.vote_id).subquery()

        stmt = select(accounts, User.register_date).outerjoin(
            User, accounts.c.vote_id == User.id,
        )
        if vote_id is not None:
            stmt = stmt.where(accounts.c.vote_id == vote_id)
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
            ))
        stmt = stmt.order_by(accounts.c.vote_id)
        if cap is not None:
            stmt = stmt.limit(cap)

        output = []
        for row in (await self.session.execute(stmt)).all():
            seconds = None
            if row.register_date is not None and row.first_vote is not None:
                seconds = (row.first_vote - row.register_date).total_seconds()
            output.append((row.vote_id, AccountFeatures(
                min_fill_duration_ms=row.min_fill,
                has_client_env=bool(row.has_env),
                ua_is_scripted=bool(row.scripted),
                seconds_register_to_first_vote=seconds,
                max_ip_group_size=row.ip_size,
                max_device_group_size=row.device_size,
                has_duplicate_payload=False,  # 尚未启用。
            )))
        return output

    # ── 处置动作（更新标记，不触发重新计票）──────────────────────────────────
    async def set_invalidated(
        self, category: str, row_id: int, value: bool
    ) -> bool:
        model = CATEGORY_MODELS[category]
        obj = await self.session.scalar(select(model).where(
            model.vote_year == self.vote_year, model.id == row_id,
        ))
        if obj is None:
            return False
        obj.invalidated = value
        await self.session.commit()
        return True

    async def upsert_review(self, user_id: str, status: str, note: str) -> None:
        from src.db_model.voter_review import VoterReview

        obj = await self.session.get(VoterReview, user_id)
        if obj is None:
            self.session.add(
                VoterReview(user_id=user_id, status=status, note=note)
            )
        else:
            obj.status = status
            obj.note = note
        await self.session.commit()
