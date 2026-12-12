"""ComputeService — orchestrates compute pipeline and writes to Redis."""

from __future__ import annotations

import json
import logging
import math
import time
import uuid
from datetime import datetime, timezone

import redis.asyncio as aioredis

from src.apps.result.compute import (
    attach_historical_ranks,
    build_segment_map,
    compute_completion_rates,
    compute_covote,
    compute_cp_ranking,
    compute_global_stats,
    compute_paper_results,
    compute_ranking,
)
from src.apps.result.compute_dao import ComputeDAO
from src.apps.result.eligibility import current_revision
from src.apps.result.whitelist import load_whitelist_db
from src.common.config import Settings
from src.common.exceptions import AppException

logger = logging.getLogger(__name__)

LOCK_TTL_MS = 300_000  # 5 minutes
_UNLOCK_SCRIPT = (
    "if redis.call('get', KEYS[1]) == ARGV[1] then "
    "return redis.call('del', KEYS[1]) else return 0 end"
)


class ComputeInProgressError(AppException):
    pass


class ComputeService:
    def __init__(
        self, compute_dao: ComputeDAO, redis: aioredis.Redis, settings: Settings
    ):
        self.dao = compute_dao
        self.redis = redis
        self.settings = settings

    def _key(self, vote_year: int, *parts: str) -> str:
        return f"result:{vote_year}:" + ":".join(parts)

    def _lock_key(self, vote_year: int) -> str:
        return f"compute_lock:{vote_year}"

    async def compute_all(self, vote_year: int) -> dict:
        """Run full computation pipeline for vote_year. Writes results to Redis."""
        if vote_year != self.settings.vote_year:
            raise AppException("VOTE_YEAR_WINDOW_UNAVAILABLE", details=422)
        lock_key = self._lock_key(vote_year)
        lock_token = uuid.uuid4().hex
        acquired = await self.redis.set(
            lock_key, lock_token, nx=True, px=LOCK_TTL_MS,
        )
        if not acquired:
            raise ComputeInProgressError("Compute already in progress")

        t0 = time.monotonic()
        try:
            s = self.settings
            vote_start_str = s.vote_start_iso.replace("Z", "+00:00")
            vote_end_str = s.vote_end_iso.replace("Z", "+00:00")
            vote_start = datetime.fromisoformat(vote_start_str)
            vote_end = datetime.fromisoformat(vote_end_str)
            # Ensure timezone-aware regardless of format
            if vote_start.tzinfo is None:
                vote_start = vote_start.replace(tzinfo=timezone.utc)
            if vote_end.tzinfo is None:
                vote_end = vote_end.replace(tzinfo=timezone.utc)
            async with self.dao.read_snapshot() as dao:
                revision = await current_revision(dao.session, vote_year)
                cutoff_at = datetime.now(timezone.utc)
                statistics_end = max(vote_start, min(vote_end, cutoff_at))
                total_hours = max(1, math.ceil(
                    (statistics_end - vote_start).total_seconds() / 3600
                ))

                archived = await dao.load_historical_ranks(vote_year)
                # Load all data
                char_votes = await dao.load_char_votes(
                    vote_year, cutoff_at=cutoff_at,
                )
                music_votes = await dao.load_music_votes(
                    vote_year, cutoff_at=cutoff_at,
                )
                cp_votes = await dao.load_cp_votes(
                    vote_year, cutoff_at=cutoff_at,
                )
                q_votes = await dao.load_questionnaire_votes(
                    vote_year, cutoff_at=cutoff_at,
                )
                q_completion = await dao.load_questionnaire_completion(
                    vote_year, cutoff_at=cutoff_at,
                )
                # 全提交历史(append-only,B-050-后补2):trend 真实净增量的数据源。
                char_history = await dao.load_char_history(
                    vote_year, cutoff_at=cutoff_at,
                )
                music_history = await dao.load_music_history(
                    vote_year, cutoff_at=cutoff_at,
                )
                cp_history = await dao.load_cp_history(
                    vote_year, cutoff_at=cutoff_at,
                )
                q_history = await dao.load_questionnaire_history(
                    vote_year, cutoff_at=cutoff_at,
                )

                # 白名单（id→名/系统ID）；CP 成员是角色 → 用角色白名单。
                # 数据源是 DB（voteable_* JOIN candidate_*(vote_year)），不再读
                # JSON 快照（Task 6，JSON loader 已退役）。
                char_wl = await load_whitelist_db(
                    dao.session, "character", vote_year)
                music_wl = await load_whitelist_db(
                    dao.session, "music", vote_year)
                if not char_wl.entries or not music_wl.entries:
                    raise AppException("WHITELIST_EMPTY", details=500)

            # Compute — gender 是"被指定为人口学轴心的那道问卷题"的分段，
            # 不再特殊处理；label_by_option 把该题的两个选项 code 映射到
            # male/female 标签。
            label_by_option = {
                s.gender_male_option_code: "male",
                s.gender_female_option_code: "female",
            }
            segment_map = build_segment_map(
                q_votes, s.gender_question_code, label_by_option,
            )
            char_ranking, char_global = compute_ranking(
                char_votes, char_wl, segment_map, vote_start, total_hours,
                history=char_history,
            )
            music_ranking, music_global = compute_ranking(
                music_votes, music_wl, segment_map, vote_start, total_hours,
                history=music_history,
            )
            attach_historical_ranks(vote_year, archived, char_ranking, music_ranking)
            cp_ranking, cp_global = compute_cp_ranking(
                cp_votes, char_wl, segment_map, {}, vote_start, total_hours,
                history=cp_history,
            )
            logger.info(
                "compute dropped tokens: vote_year=%d chars=%s musics=%s cps=%s",
                vote_year, char_global["dropped"], music_global["dropped"],
                cp_global["dropped"],
            )

            all_voters = (
                {uid for uid, _, _ in char_votes}
                | {uid for uid, _, _ in music_votes}
                | {uid for uid, _, _ in cp_votes}
                | {uid for uid, _ in q_votes}
            )
            global_stats = compute_global_stats(
                char_votes, music_votes, cp_votes, q_votes, segment_map
            )
            completion_rates = compute_completion_rates(
                q_completion, all_voters
            )
            paper_results = compute_paper_results(
                q_votes, segment_map, vote_start=vote_start, total_hours=total_hours,
                history=q_history,
            )
            char_covote = compute_covote(char_votes, char_wl, top_k=100)
            music_covote = compute_covote(music_votes, music_wl, top_k=100)

            # Scan before the transaction; remove only obsolete main-snapshot keys.
            current_paper_keys = {
                self._key(vote_year, "paper", qid) for qid in paper_results
            }
            stale_paper_keys = []
            async for key in self.redis.scan_iter(
                match=self._key(vote_year, "paper", "*")
            ):
                decoded = key.decode() if isinstance(key, bytes) else key
                if decoded not in current_paper_keys:
                    stale_paper_keys.append(key)

            # Bulk write to Redis
            pipe = self.redis.pipeline()
            if stale_paper_keys:
                pipe.delete(*stale_paper_keys)
            pipe.set(self._key(vote_year, "timeline"), json.dumps({
                "vote_start": vote_start.isoformat(),
                "vote_end": vote_end.isoformat(),
                "statistics_end": statistics_end.isoformat(),
                "cutoff_at": cutoff_at.isoformat(),
                "computed_disposition_revision": revision,
                "generated_at": datetime.now(timezone.utc).isoformat(),
            }))
            # Freeze zero-vote participants with the same candidate list as the ranking.
            zero_tail = {}
            for category, wl, ranking in (
                ("character", char_wl, char_ranking), ("music", music_wl, music_ranking)
            ):
                ranked = {e["voteable_id"] for e in ranking}
                ordered = sorted(wl.entries, key=lambda e: (e.system_id, e.voteable_id))
                zero_tail[category] = [
                    [e.voteable_id, e.name]
                    for e in ordered
                    if e.voteable_id not in ranked
                ]
            pipe.set(self._key(vote_year, "archive_zero_tail"), json.dumps(zero_tail))
            pipe.set(self._key(vote_year, "chars", "ranking"), json.dumps(char_ranking))
            pipe.set(self._key(vote_year, "chars", "global"), json.dumps(char_global))
            pipe.set(
                self._key(vote_year, "musics", "ranking"), json.dumps(music_ranking)
            )
            pipe.set(self._key(vote_year, "musics", "global"), json.dumps(music_global))
            pipe.set(self._key(vote_year, "cps", "ranking"), json.dumps(cp_ranking))
            pipe.set(self._key(vote_year, "cps", "global"), json.dumps(cp_global))
            pipe.set(self._key(vote_year, "global_stats"), json.dumps(global_stats))
            pipe.set(
                self._key(vote_year, "completion_rates"), json.dumps(completion_rates)
            )
            pipe.set(self._key(vote_year, "covote", "chars"), json.dumps(char_covote))
            pipe.set(self._key(vote_year, "covote", "musics"), json.dumps(music_covote))
            for qid, data in paper_results.items():
                pipe.set(self._key(vote_year, "paper", qid), json.dumps(data))
            # 快照版本:高级搜索缓存 key 的组成部分(advanced_search/service.py),
            # 人工重算后版本翻转 → 旧筛选缓存自然失效。
            pipe.set(self._key(vote_year, "computed_disposition_revision"), revision)
            pipe.set(
                self._key(vote_year, "snapshot_version"),
                uuid.uuid4().hex,
            )
            await pipe.execute()

            duration = round(time.monotonic() - t0, 2)
            logger.info(
                "Compute complete for vote_year=%d in %.2fs", vote_year, duration
            )
            return {
                "ok": True,
                "vote_year": vote_year,
                "duration_seconds": duration,
                "computed_disposition_revision": revision,
                "counts": {
                    "chars": len(char_ranking),
                    "musics": len(music_ranking),
                    "cps": len(cp_ranking),
                    "questions": len(paper_results),
                },
            }
        finally:
            # A finished task must not release a different task's lease.
            await self.redis.eval(_UNLOCK_SCRIPT, 1, lock_key, lock_token)
