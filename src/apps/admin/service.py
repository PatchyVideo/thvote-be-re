"""Admin service — wraps ComputeService and ComputeDAO."""

from __future__ import annotations

import json
import uuid

import redis.asyncio as aioredis
from sqlalchemy import desc, func as sqlfunc, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from src.apps.admin.disposition import AdminPrincipal, SHARED_ADMIN
from src.apps.admin.schemas import ImportCandidatesRequest
from src.apps.admin.sync.progress import (
    clear_current_run,
    get_current_run,
    get_progress,
    set_cancel_signal,
    set_current_run,
)
from src.apps.admin.sync.runner import COLLECTION_CONFIG
from src.apps.result.compute_dao import ComputeDAO
from src.apps.questionnaire.dao import QuestionnaireDAO
from src.apps.result.compute_service import ComputeService
from src.apps.result.dao import ResultNotComputedError
from src.apps.user.dao import UserDAO
from src.db_model.sync_run_log import SyncRunLog


class AdminService:
    def __init__(
        self,
        compute_service: ComputeService,
        compute_dao: ComputeDAO,
        session: AsyncSession | None = None,
        actor: AdminPrincipal = SHARED_ADMIN,
    ):
        self.compute_service = compute_service
        self.compute_dao = compute_dao
        self._session = session
        self.actor = actor

    async def compute_results(self, vote_year: int) -> dict:
        return await self.compute_service.compute_all(vote_year)

    async def import_candidates(self, request: ImportCandidatesRequest) -> int:
        items = [item.model_dump(exclude_none=False) for item in request.items]
        return await self.compute_dao.upsert_candidates(
            request.vote_year, request.category, items
        )

    async def finalize_ranking(self, vote_year: int, *, overwrite: bool = False) -> int:
        """Read computed Redis ranking and archive to final_ranking PG table."""
        redis = self.compute_service.redis
        categories = {"character": "chars", "music": "musics", "cp": "cps"}
        prefix = f"result:{vote_year}:"
        keys = [prefix + "archive_zero_tail"] + [
            f"{prefix}{key}:{part}" for key in categories.values()
            for part in ("ranking", "global")
        ]
        version, published, tail, *snapshots = await redis.mget(
            [
                prefix + "snapshot_version",
                prefix + "computed_disposition_revision",
                *keys,
            ]
        )
        if not version or published is None:
            raise ResultNotComputedError(
                "Missing snapshot version or disposition revision"
            )
        departments = {}
        if tail is not None and all(data is not None for data in snapshots):
            zero_tail = json.loads(tail)
            for category, ranking, stats in zip(
                categories, snapshots[::2], snapshots[1::2], strict=True,
            ):
                if category != "cp" and category not in zero_tail:
                    continue
                departments[category] = (
                    json.loads(ranking), json.loads(stats)["total_votes"],
                    zero_tail.get(category, []),
                )
        return await self.compute_dao.save_final_rankings(
            vote_year,
            departments,
            overwrite=overwrite,
            expected_revision=int(published),
        )

    async def list_users(
        self, email: str | None, phone: str | None, page: int, page_size: int
    ) -> dict:
        user_dao = UserDAO(self._session)
        users, total = await user_dao.search_users(email, phone, page, page_size)
        return {"items": users, "total": total}

    async def get_user_detail(self, user_id: str) -> dict | None:
        user_dao = UserDAO(self._session)
        user = await user_dao.get_by_id_any(user_id)
        if user is None:
            return None
        # 投票状态读真实提交表 raw_*(路径 A);此前读的 character/music/cp/questionnaire
        # 死表(路径 B)已随 vote_data 模块删除——它们无写入方、永远为空,显示不准。
        from src.apps.submit.dao import SubmitDAO

        year = self.compute_service.settings.vote_year
        submitted = await SubmitDAO(self._session, year).has_submit(user_id)
        paper_answers = await QuestionnaireDAO(self._session).get_answers(
            user_id, year,
        )
        return {
            "user": user,
            "vote_submitted": {
                "character": submitted["characters"],
                "music": submitted["musics"],
                "cp": submitted["cps"],
                "paper": bool(paper_answers),
                "dojin": submitted["dojin"],
            },
        }

    async def ban_user(self, user_id: str):
        return await UserDAO(self._session).set_removed(
            user_id,
            removed=True,
            actor=self.actor,
            current_year=self.compute_service.settings.vote_year,
        )

    async def unban_user(self, user_id: str):
        return await UserDAO(self._session).set_removed(
            user_id,
            removed=False,
            actor=self.actor,
            current_year=self.compute_service.settings.vote_year,
        )

    async def get_ranking_preview(
        self, vote_year: int | None, category: str, limit: int
    ) -> list[dict]:
        year = vote_year or self.compute_service.settings.vote_year
        cat_key = {"character": "chars", "music": "musics", "cp": "cps"}.get(category)
        if not cat_key:
            return []
        key = f"result:{year}:{cat_key}:ranking"
        raw = await self.compute_service.redis.get(key)
        if not raw:
            return []
        entries = json.loads(raw)
        return entries[:limit]

    async def list_candidates(
        self, category: str, vote_year: int, q: str | None, page: int, page_size: int
    ) -> dict:
        rows, total = await self.compute_dao.list_candidates(
            category, vote_year, q, page, page_size
        )
        return {"items": rows, "total": total}

    async def delete_candidate(self, candidate_id: int, category: str) -> bool:
        return await self.compute_dao.delete_candidate(candidate_id, category)

    def get_candidate_fields(self, category: str) -> list[dict]:
        from src.apps.admin.candidate_service import candidate_field_specs
        return candidate_field_specs(category)

    async def import_candidates_from_content(
        self,
        vote_year: int,
        category: str,
        fmt: str,
        content: str,
        dry_run: bool,
    ) -> dict:
        from src.apps.admin.candidate_service import parse_content, validate_items

        rows, parse_errors = parse_content(fmt, content)
        if parse_errors:
            return {"parse_error": parse_errors[0]["reason"]}
        valid, rejected = validate_items(category, rows)
        objects, existing = await self.compute_dao.candidate_import_context(
            category, vote_year, [int(item["voteable_id"]) for item in valid],
        )
        preview = []
        writes = []
        counts = {"create": 0, "update": 0, "unchanged": 0}
        for item in valid:
            vid = int(item["voteable_id"])
            line = item["line"]
            if vid not in objects:
                rejected.append({"line": line, "reason": f"投票对象不存在：{vid}"})
                continue
            sort = (
                int(item["sort_order"]) if "sort_order" in item else existing.get(vid)
            )
            action = ("create" if vid not in existing else
                      "unchanged" if sort == existing[vid] else "update")
            counts[action] += 1
            preview.append({
                **objects[vid], "line": line, "voteable_id": vid,
                "sort_order": sort, "action": action,
            })
            if action != "unchanged":
                writes.append({"voteable_id": vid, "sort_order": sort})
        imported = 0
        applied = not dry_run and not rejected and bool(preview)
        if applied and writes:
            imported = await self.compute_dao.upsert_candidates(
                vote_year, category, writes
            )
        return {
            "valid": preview,
            "valid_count": len(preview),
            "rejected": sorted(rejected, key=lambda r: r["line"]),
            "imported": imported,
            "applied": applied,
            **{f"{key}_count": value for key, value in counts.items()},
        }

    async def update_candidate(
        self, candidate_id: int, category: str, fields: dict
    ) -> str:
        return await self.compute_dao.update_candidate(
            candidate_id, category, fields
        )

    # ── nomination review ───────────────────────────────────────────────────

    async def list_nominations(
        self, status: str | None, page: int, page_size: int,
        *, vote_year: int, scope: str
    ) -> dict:
        from src.apps.submit.dao import SubmitDAO

        dao = SubmitDAO(self._session)
        rows, total = await dao.list_nominations(
            status, page, page_size, vote_year=vote_year, scope=scope
        )
        return {"items": rows, "total": total}

    async def review_nomination(
        self, nom_id: int, approve: bool, reason: str,
        *, vote_year: int,
    ) -> bool:
        from src.apps.submit.dao import SubmitDAO

        dao = SubmitDAO(self._session)
        status = "approved" if approve else "rejected"
        return await dao.set_nomination_status(
            nom_id, status, self.actor.actor_id, None if approve else reason,
            vote_year=vote_year, actor=self.actor,
        )

    # ── candidate merge (B-040) ─────────────────────────────────────────────

    async def merge_candidate(
        self, candidate_id: int, target_id: int, category: str
    ) -> str:
        return await self.compute_dao.set_merged_into(
            candidate_id, category, target_id
        )

    async def unmerge_candidate(self, candidate_id: int, category: str) -> str:
        return await self.compute_dao.set_merged_into(
            candidate_id, category, None
        )

    async def list_merges(self, category: str, vote_year: int) -> list[dict]:
        return await self.compute_dao.list_merges(category, vote_year)

    async def list_activity_logs(
        self,
        user_id: str | None,
        action: str | None,
        since: str | None,
        page: int,
        page_size: int,
    ) -> dict:
        from datetime import datetime
        from types import SimpleNamespace
        from sqlalchemy import desc
        from src.apps.user.dao import decrypt_activity_field
        from src.db_model.activity_log import ActivityLog

        # 只 SELECT 端点实际用到的 5 列,而非整个 ORM 实体。真实测试库的
        # activity_log 表由早期 init_db/stamp 路径建成,可能缺后加的审计列
        # (target_email/old_value/additional_fingerprint 等);`select(ActivityLog)`
        # 会 SELECT 全部映射列 → 缺列即 500。只取所需列可规避,也更省。
        query = select(
            ActivityLog.id,
            ActivityLog.event_type,
            ActivityLog.user_id,
            ActivityLog.requester_ip,
            ActivityLog.created_at,
        )
        if user_id:
            query = query.where(ActivityLog.user_id == user_id)
        if action:
            query = query.where(ActivityLog.event_type == action)
        if since:
            try:
                dt = datetime.fromisoformat(since.replace("Z", "+00:00"))
            except ValueError:
                from fastapi import HTTPException
                raise HTTPException(
                    status_code=400, detail="INVALID_SINCE_FORMAT"
                )
            query = query.where(ActivityLog.created_at >= dt)

        total = (await self._session.execute(
            select(sqlfunc.count()).select_from(query.subquery())
        )).scalar_one()
        rows = (await self._session.execute(
            query.order_by(desc(ActivityLog.created_at))
            .offset((page - 1) * page_size).limit(page_size)
        )).all()
        items = [
            SimpleNamespace(
                id=r.id,
                event_type=r.event_type,
                user_id=r.user_id,
                requester_ip=decrypt_activity_field(
                    "requester_ip", r.event_type, r.requester_ip
                ),
                created_at=r.created_at,
            )
            for r in rows
        ]
        return {"items": items, "total": total}

    async def export_votes_csv(self, vote_year: int, category: str):
        """Async generator yielding CSV rows (header first, then data)."""
        import json as _json
        from src.db_model.raw_submit import (
            RawCharacterSubmit, RawMusicSubmit, RawCPSubmit,
            RawPaperSubmit, RawDojinSubmit,
        )
        _models = {
            "character": RawCharacterSubmit,
            "music": RawMusicSubmit,
            "cp": RawCPSubmit,
            "paper": RawPaperSubmit,
            "dojin": RawDojinSubmit,
        }
        model = _models.get(category)
        if model is None:
            return

        yield "vote_id,attempt,created_at,user_ip,payload\n"

        offset = 0
        batch_size = 500
        while True:
            rows = (await self._session.execute(
                select(model).where(model.vote_year == vote_year)
                .order_by(model.id).offset(offset).limit(batch_size)
            )).scalars().all()
            if not rows:
                break
            for r in rows:
                payload = getattr(r, "payload", None) or getattr(r, "papers_json", "")
                payload_str = (
                    _json.dumps(payload, ensure_ascii=False).replace('"', '""')
                )
                created = r.created_at.isoformat() if r.created_at else ""
                yield (
                    f'"{r.vote_id}",{r.attempt or ""},'
                    f'"{created}","{r.user_ip}","{payload_str}"\n'
                )
            offset += batch_size

    async def get_stats(self, vote_year: int | None = None) -> dict:
        from datetime import datetime, timezone
        from src.db_model.user import User
        from src.db_model.raw_submit import (
            RawCharacterSubmit, RawMusicSubmit, RawCPSubmit,
            RawDojinSubmit,
        )

        year = vote_year or self.compute_service.settings.vote_year
        settings = self.compute_service.settings

        now = datetime.now(timezone.utc)
        start = datetime.fromisoformat(settings.vote_start_iso.replace("Z", "+00:00"))
        end = datetime.fromisoformat(settings.vote_end_iso.replace("Z", "+00:00"))
        if now < start:
            window_status = "upcoming"
        elif now > end:
            window_status = "closed"
        else:
            window_status = "open"

        total_users = (await self._session.execute(
            select(sqlfunc.count()).select_from(User).where(User.removed.is_(False))
        )).scalar_one()

        async def _count_distinct_voters(model):
            return (await self._session.execute(
                select(sqlfunc.count(sqlfunc.distinct(model.vote_id)))
                .select_from(model).where(model.vote_year == year)
            )).scalar_one()

        return {
            "vote_year": year,
            "total_users": total_users,
            "vote_window": {
                "status": window_status,
                "start": settings.vote_start_iso,
                "end": settings.vote_end_iso,
            },
            "submissions": {
                "character": await _count_distinct_voters(RawCharacterSubmit),
                "music": await _count_distinct_voters(RawMusicSubmit),
                "cp": await _count_distinct_voters(RawCPSubmit),
                "paper": await QuestionnaireDAO(self._session).count_submitters(year),
                "dojin": await _count_distinct_voters(RawDojinSubmit),
            },
        }


# ── SyncService ───────────────────────────────────────────────────────────────


class SyncService:
    def __init__(
        self,
        session: AsyncSession,
        session_maker: async_sessionmaker,
        redis: aioredis.Redis,
        settings,
    ) -> None:
        self._session = session
        self._session_maker = session_maker
        self._redis = redis
        self._settings = settings

    async def start_sync(self, request, initiated_by: str = "api") -> str:
        run_id = str(uuid.uuid4())
        collections_to_run = (
            request.collections or [cfg[1] for cfg in COLLECTION_CONFIG]
        )
        log = SyncRunLog(
            run_id=run_id,
            status="running",
            collections=collections_to_run,
            initiated_by=initiated_by,
        )
        self._session.add(log)
        await self._session.commit()
        await set_current_run(self._redis, run_id)
        return run_id

    async def get_status(self) -> dict:
        run_id = await get_current_run(self._redis)
        if not run_id:
            return {"run_id": None, "status": "idle"}
        progress = await get_progress(self._redis, run_id)
        if not progress:
            return {"run_id": run_id, "status": "idle"}
        return {
            "run_id": run_id,
            "status": progress.get("status", "running"),
            "current_collection": progress.get("current_collection"),
            "processed": int(progress.get("processed", 0)),
            "total": int(progress.get("total", 0)),
            "inserted": int(progress.get("inserted", 0)),
            "skipped": int(progress.get("skipped", 0)),
            "errors": int(progress.get("errors", 0)),
        }

    async def get_history(self, page: int = 1, page_size: int = 20) -> dict:
        total = (await self._session.execute(
            select(sqlfunc.count()).select_from(SyncRunLog)
        )).scalar_one()
        rows = (await self._session.execute(
            select(SyncRunLog)
            .order_by(desc(SyncRunLog.started_at))
            .offset((page - 1) * page_size)
            .limit(page_size)
        )).scalars().all()
        return {"items": rows, "total": total}

    async def cancel(self) -> None:
        run_id = await get_current_run(self._redis)
        if run_id:
            await set_cancel_signal(self._redis, run_id)

    async def complete_run(
        self,
        run_id: str,
        inserted: int,
        skipped: int,
        errors: int,
        status: str = "completed",
    ) -> None:
        from datetime import datetime, timezone
        result = await self._session.execute(
            select(SyncRunLog).where(SyncRunLog.run_id == run_id)
        )
        log = result.scalar_one_or_none()
        if log:
            log.status = status
            log.completed_at = datetime.now(timezone.utc)
            log.inserted = inserted
            log.skipped = skipped
            log.errors = errors
            await self._session.commit()
        await clear_current_run(self._redis)
