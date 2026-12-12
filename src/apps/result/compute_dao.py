"""ComputeDAO — reads raw vote + candidate data from PostgreSQL for computation."""

from __future__ import annotations

import logging
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import datetime
from typing import Any

from sqlalchemy import delete, false, select, text, update
from sqlalchemy.ext.asyncio import AsyncSession

from src.apps.questionnaire.assembler import assemble_structure
from src.apps.questionnaire.completion import completed_questionnaire_ids
from src.apps.questionnaire.dao import QuestionnaireDAO, effective_latest_batch
from src.apps.questionnaire.structure_index import StructureIndex
from src.apps.result.dao import ResultNotComputedError
from src.apps.result.whitelist import load_whitelist_db
from src.apps.result.eligibility import (
    current_revision,
    excluded_user_ids,
    lock_publication_year,
)
from src.db_model.candidate import CandidateCharacter, CandidateMusic, FinalRanking
from src.db_model.questionnaire_def import OptionDef, PaperAnswer, QuestionDef
from src.db_model.raw_submit import (
    RawCharacterSubmit,
    RawCPSubmit,
    RawMusicSubmit,
)

logger = logging.getLogger(__name__)


def _normalize_items(raw_list: list) -> list[dict]:
    """Backward-compat: old list[str] → list[dict]."""
    result = []
    for item in raw_list or []:
        if isinstance(item, str):
            result.append({"id": item, "first": False, "reason": None})
        elif isinstance(item, dict):
            result.append(item)
    return result


class RankingAlreadyFinalized(Exception):
    """An operator must explicitly authorize replacing an official year."""


class StaleRanking(Exception):
    """The selected snapshot predates a disposition."""


class ComputeDAO:
    def __init__(self, session: AsyncSession):
        self.session = session

    @asynccontextmanager
    async def read_snapshot(self) -> AsyncIterator[ComputeDAO]:
        """Pin eligibility, revision and all input rows to one PostgreSQL snapshot."""
        if self.session.get_bind().dialect.name != "postgresql":
            yield self
            return
        if self.session.in_transaction():
            # A caller's existing transaction may already have issued queries.
            async with AsyncSession(self.session.bind) as reader:
                async with ComputeDAO(reader).read_snapshot() as dao:
                    yield dao
            return
        async with self.session.begin():
            await self.session.execute(text(
                "SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY"
            ))
            yield self

    @staticmethod
    def _row_order_key(row) -> tuple[int, datetime, int]:
        """Server-authoritative recency key: attempt first, then created_at, then id.

        New submits always carry a monotonically increasing server-computed
        ``attempt`` (1, 2, ...), so a newer attempt beats an older one even if
        clock skew or a previously forged future ``created_at`` exists. Legacy
        rows with ``attempt=NULL`` share tier 0 and fall back to ``created_at``.
        """
        return (row.attempt or 0, row.created_at, getattr(row, "id", 0) or 0)

    @staticmethod
    def _latest_per_vote(
        rows: list,
    ) -> list[tuple[str, datetime, list[dict]]]:
        """每个 vote_id 取最新一行(attempt desc, created_at desc, id desc)。
        账号资格在 SQL 层过滤。最新行作废时整个账号退出该部门计票，不回退旧票。
        sqlite/PG 通吃,不用 DISTINCT ON。
        """
        ordered = sorted(rows, key=ComputeDAO._row_order_key, reverse=True)
        latest: dict[str, Any] = {}
        for r in ordered:
            if r.vote_id not in latest:
                latest[r.vote_id] = r  # desc 排序后首次出现 = 最新行
        return [
            (r.vote_id, r.created_at, _normalize_items(r.payload))
            for r in latest.values()
            if not r.invalidated  # 最新行被作废 → 丢弃整个 vote_id
        ]

    @staticmethod
    def _history_per_vote(
        rows: list,
    ) -> list[tuple[str, datetime, int, list[dict]]]:
        """每个 vote_id 的**全部**提交行(而非仅最新一行)。

        选民排除口径与 `_latest_per_vote` 完全一致:按 (coalesce(attempt,0),
        created_at, id) 判定该 vote_id 的最新行，若最新行作废则不返回该账号的任何行；
        否则返回该 vote_id 的全部行——
        包括被单独标记 invalidated 的历史行(作废历史行不影响计票口径,设计稿
        §四)。同一 attempt/时间的行按 id 顺序返回，供趋势稳定排序。
        """
        by_vote: dict[str, list] = {}
        for r in rows:
            by_vote.setdefault(r.vote_id, []).append(r)

        result: list[tuple[str, datetime, int, list[dict]]] = []
        for vote_rows in by_vote.values():
            newest = max(vote_rows, key=ComputeDAO._row_order_key)
            if newest.invalidated:
                continue  # 最新行被作废 → 丢弃整个 vote_id,与 _latest_per_vote 同口径
            for r in sorted(vote_rows, key=ComputeDAO._row_order_key):
                result.append((
                    r.vote_id, r.created_at, r.attempt or 0,
                    _normalize_items(r.payload),
                ))
        return result

    async def _load_raw_rows(
        self,
        model: type[RawCharacterSubmit] | type[RawMusicSubmit] | type[RawCPSubmit],
        vote_year: int, cutoff_at: datetime | None,
    ) -> list:
        stmt = (
            select(model)
            .where(
                model.vote_year == vote_year,
                model.vote_id.not_in(excluded_user_ids(vote_year)),
            )
            .execution_options(populate_existing=True)
        )
        if cutoff_at is not None:
            stmt = stmt.where(model.created_at <= cutoff_at)
        return list((await self.session.execute(stmt)).scalars().all())

    async def load_char_votes(
        self, vote_year: int, cutoff_at: datetime | None = None,
    ) -> list[tuple[str, datetime, list[dict]]]:
        rows = await self._load_raw_rows(RawCharacterSubmit, vote_year, cutoff_at)
        return self._latest_per_vote(rows)

    async def load_music_votes(
        self, vote_year: int, cutoff_at: datetime | None = None,
    ) -> list[tuple[str, datetime, list[dict]]]:
        rows = await self._load_raw_rows(RawMusicSubmit, vote_year, cutoff_at)
        return self._latest_per_vote(rows)

    async def load_cp_votes(
        self, vote_year: int, cutoff_at: datetime | None = None,
    ) -> list[tuple[str, datetime, list[dict]]]:
        rows = await self._load_raw_rows(RawCPSubmit, vote_year, cutoff_at)
        return self._latest_per_vote(rows)

    async def load_char_history(
        self, vote_year: int, cutoff_at: datetime | None = None,
    ) -> list[tuple[str, datetime, int, list[dict]]]:
        rows = await self._load_raw_rows(RawCharacterSubmit, vote_year, cutoff_at)
        return self._history_per_vote(rows)

    async def load_music_history(
        self, vote_year: int, cutoff_at: datetime | None = None,
    ) -> list[tuple[str, datetime, int, list[dict]]]:
        rows = await self._load_raw_rows(RawMusicSubmit, vote_year, cutoff_at)
        return self._history_per_vote(rows)

    async def load_cp_history(
        self, vote_year: int, cutoff_at: datetime | None = None,
    ) -> list[tuple[str, datetime, int, list[dict]]]:
        rows = await self._load_raw_rows(RawCPSubmit, vote_year, cutoff_at)
        return self._history_per_vote(rows)

    async def _load_paper_rows(
        self, vote_year: int, cutoff_at: datetime | None,
    ) -> list[PaperAnswer]:
        stmt = select(PaperAnswer).where(
            PaperAnswer.vote_year == vote_year,
            PaperAnswer.vote_id.not_in(excluded_user_ids(vote_year)),
        ).execution_options(populate_existing=True)
        if cutoff_at is not None:
            stmt = stmt.where(PaperAnswer.created_at <= cutoff_at)
        stmt = stmt.order_by(PaperAnswer.created_at, PaperAnswer.id)
        return list((await self.session.execute(stmt)).scalars().all())

    @staticmethod
    def _answers_to_items(
        rows, q_codes: dict, o_codes: dict
    ) -> tuple[list[dict], int, int]:
        """把一批 paper_answer 行映射为语义 code 的 items。

        题/选项缺 code 的会被跳过(无法按语义码寻址):整行(问题缺 code)
        或单个选项(选项缺 code,该行其余有 code 的选项仍保留)都计入跳过
        汇总。返回 (items, skipped_questions, skipped_options)。
        """
        items: list[dict] = []
        skipped_questions = 0
        skipped_options = 0
        for r in rows:
            if r.active_question_id is None:
                continue
            qcode = q_codes.get(r.active_question_id)
            if not qcode:
                skipped_questions += 1
                continue
            answers = []
            for oid in r.selected_option_ids or []:
                ocode = o_codes.get(oid)
                if ocode:
                    answers.append(ocode)
                else:
                    skipped_options += 1
            items.append({
                "id": qcode,
                "answer": answers,
                "answer_str": r.input_text,
                "ts": r.created_at,
            })
        return items, skipped_questions, skipped_options

    async def _answer_codes(
        self,
    ) -> tuple[dict[int, str | None], dict[int, str | None]]:
        questions = await self.session.execute(select(QuestionDef.id, QuestionDef.code))
        options = await self.session.execute(select(OptionDef.id, OptionDef.code))
        return ({i: code for i, code in questions}, {i: code for i, code in options})

    async def load_questionnaire_votes(
        self, vote_year: int, cutoff_at: datetime | None = None,
    ) -> list[tuple[str, list[dict]]]:
        """从 paper_answer(B-039 结构化表)读问卷回答,按语义 code 输出。

        底层为 append-only 批次存储(B-050-后补2):同一 vote_id 可能有多个批次
        (改票=追加新批次),按 vote_id 分组后先经 latest_batch 只取最新批,
        再对存活行做 code 映射(_answers_to_items)。

        最新批次作废后整个账号退出问卷统计，不回退旧提交。
        """
        q_codes, o_codes = await self._answer_codes()
        rows = await self._load_paper_rows(vote_year, cutoff_at)

        rows_by_vote: dict[str, list] = {}
        for r in rows:
            rows_by_vote.setdefault(r.vote_id, []).append(r)

        grouped: dict[str, list[dict]] = {}
        skipped_questions = 0
        skipped_options = 0
        for vote_id, vote_rows in rows_by_vote.items():
            items, sq, so = self._answers_to_items(
                effective_latest_batch(vote_rows), q_codes, o_codes
            )
            skipped_questions += sq
            skipped_options += so
            if items:
                grouped[vote_id] = items
        if skipped_questions or skipped_options:
            logger.debug(
                "questionnaire feed: skipped %d rows (question without code), "
                "%d options without code",
                skipped_questions,
                skipped_options,
            )
        return list(grouped.items())

    async def load_questionnaire_completion(
        self, vote_year: int, cutoff_at: datetime | None = None,
    ) -> dict[str, set[str]]:
        """Complete voters per real questionnaire, independent of semantic codes."""
        structure_rows = await QuestionnaireDAO(self.session).load_structure_rows()
        index = StructureIndex(assemble_structure(*structure_rows))
        completed_by_id: dict[int, set[str]] = {
            qn["id"]: set() for qn in index.questionnaires
        }
        configured_ids = {
            qn["id"] for qn in index.questionnaires
            if any(g.get("questions") for g in qn["questionGroups"])
        }
        answers = await self._load_paper_rows(vote_year, cutoff_at)
        by_vote: dict[str, list] = {}
        for answer in answers:
            by_vote.setdefault(answer.vote_id, []).append(answer)
        fields = (
            "questionnaire_id", "group_id", "active_question_id",
            "selected_option_ids", "input_text",
        )
        for vote_id, vote_rows in by_vote.items():
            rows = [
                {key: getattr(row, key) for key in fields}
                for row in effective_latest_batch(vote_rows)
            ]
            completed = completed_questionnaire_ids(index, rows) & configured_ids
            for qn_id in completed:
                completed_by_id[qn_id].add(vote_id)
        return {
            qn["key"]: completed_by_id[qn["id"]] for qn in index.questionnaires
        }

    async def load_questionnaire_history(
        self, vote_year: int, cutoff_at: datetime | None = None,
    ) -> list[tuple[str, datetime, int, list[dict]]]:
        """问卷回答按批次(attempt)输出全历史,每个批次一个元组。

        最新批次作废时排除整个账号；否则跳过作废历史批次。
        按 (vote_id, coalesce(attempt,0)) 分批(NULL attempt =
        0017 迁移前存量,视为单一批次),批次 created_at 取组内行的最大值,
        items 复用 `_answers_to_items` 的 code 映射/跳过逻辑,与
        `load_questionnaire_votes` 完全一致。
        """
        q_codes, o_codes = await self._answer_codes()
        rows = await self._load_paper_rows(vote_year, cutoff_at)

        rows_by_batch: dict[tuple[str, int], list] = {}
        rows_by_vote: dict[str, list] = {}
        for r in rows:
            rows_by_batch.setdefault((r.vote_id, r.attempt or 0), []).append(r)
            rows_by_vote.setdefault(r.vote_id, []).append(r)
        eligible = {
            vid for vid, batch in rows_by_vote.items() if effective_latest_batch(batch)
        }

        skipped_questions = 0
        skipped_options = 0
        history: list[tuple[str, datetime, int, list[dict]]] = []
        for (vote_id, attempt), batch_rows in rows_by_batch.items():
            if vote_id not in eligible or any(r.invalidated for r in batch_rows):
                continue
            items, sq, so = self._answers_to_items(batch_rows, q_codes, o_codes)
            skipped_questions += sq
            skipped_options += so
            batch_created_at = max(r.created_at for r in batch_rows)
            history.append((vote_id, batch_created_at, attempt, items))
        if skipped_questions or skipped_options:
            logger.debug(
                "questionnaire history: skipped %d rows (question without code), "
                "%d options without code",
                skipped_questions,
                skipped_options,
            )
        return history

    async def upsert_candidates(
        self, vote_year: int, category: str, items: list[dict]
    ) -> int:
        """Bulk upsert candidate rows. Returns number of rows upserted.

        After voteable refactor, items contain voteable_id as the unique key.
        """
        Model = CandidateCharacter if category == "character" else CandidateMusic
        model_columns = {
            c.key for c in Model.__table__.columns if c.key not in ("id", "vote_year")
        }
        count = 0
        for item in items:
            filtered = {k: v for k, v in item.items() if k in model_columns}
            vid = int(filtered.get("voteable_id", 0))
            if not vid:
                continue
            existing = (
                await self.session.execute(
                    select(Model).where(
                        Model.vote_year == vote_year,
                        Model.voteable_id == vid,
                    )
                )
            ).scalar_one_or_none()
            if existing:
                for k, v in filtered.items():
                    if k != "voteable_id" and hasattr(existing, k):
                        setattr(existing, k, v)
            else:
                row = Model(vote_year=vote_year, **filtered)
                self.session.add(row)
            count += 1
        await self.session.commit()
        return count

    async def load_historical_ranks(
        self, year: int,
    ) -> dict[tuple[str, int, int], dict]:
        rows = await self.session.scalars(select(FinalRanking).where(
            FinalRanking.vote_year.in_([year - 1, year - 2]),
            FinalRanking.category.in_(["character", "music"]),
            FinalRanking.voteable_id.is_not(None),
        ))
        return {
            (r.category, r.voteable_id, r.vote_year): {
                "rank": r.rank,
                "display_rank": (r.rank if r.display_rank is None else r.display_rank),
                "vote_count": r.vote_count,
                "first_vote_count": r.first_vote_count,
                "vote_percentage": r.vote_percentage,
                "first_vote_percentage": r.first_vote_percentage,
            }
            for r in rows
        }

    async def _lock_final_ranking_year(self, vote_year: int, overwrite: bool) -> None:
        """Lock even when there are no archived rows yet."""
        if self.session.get_bind().dialect.name == "postgresql":
            await lock_publication_year(self.session, vote_year)
        else:
            # SQLite obtains its write lock without changing any row.
            await self.session.execute(update(FinalRanking).where(false()).values(
                rank=FinalRanking.rank,
            ))
        if not overwrite and await self.session.scalar(
            select(FinalRanking.id).where(FinalRanking.vote_year == vote_year).limit(1)
        ) is not None:
            raise RankingAlreadyFinalized(vote_year)

    async def save_final_ranking(
        self, vote_year: int, category: str, entries: list[dict], total_votes: int,
        zero_tail: list[tuple[int, str]], *, overwrite: bool = False,
    ) -> int:
        """Single-department caller; the transaction owner commits the archive."""
        await self._lock_final_ranking_year(vote_year, overwrite)
        return await self._replace_final_department(
            vote_year, category, entries, total_votes, zero_tail,
        )

    async def save_final_rankings(
        self, vote_year: int, departments: dict[str, tuple[list, int, list]],
        *, expected_revision: int, overwrite: bool = False,
    ) -> int:
        await self._lock_final_ranking_year(vote_year, overwrite)
        if await current_revision(self.session, vote_year) != expected_revision:
            raise StaleRanking(vote_year)
        for category in ("character", "music"):
            if category not in departments:
                raise ResultNotComputedError(f"Missing {category} snapshot")
            ranking, _, tail = departments[category]
            if not ranking and not tail:
                raise ResultNotComputedError(f"Empty {category} archive")
        total = 0
        for category, (ranking, voters, tail) in departments.items():
            total += await self._replace_final_department(
                vote_year, category, ranking, voters, tail,
            )
        await self.session.commit()
        return total

    async def _replace_final_department(
        self, vote_year: int, category: str, entries: list[dict], total_votes: int,
        zero_tail: list[tuple[int, str]],
    ) -> int:
        """Replace this category's complete archive, preserving tied display ranks."""
        has_voteables = category in ("character", "music")
        whitelist = None
        names: dict[str, set[int]] = {}
        if has_voteables and any(e.get("voteable_id") is None for e in entries):
            whitelist = await load_whitelist_db(self.session, category, vote_year)
            for item in whitelist.entries:
                names.setdefault(item.name, set()).add(item.voteable_id)

        # A snapshot is a complete list. Replace it in one transaction rather than
        # updating ranks by name, which can collide when two objects swap ranks.
        await self.session.execute(delete(FinalRanking).where(
            FinalRanking.vote_year == vote_year,
            FinalRanking.category == category,
        ))
        for ordinal, entry in enumerate(entries, start=1):
            rank_data = (entry.get("rank") or [{}])[0]
            voteable_id = entry.get("voteable_id") if has_voteables else None
            if voteable_id is None and whitelist is not None:
                # Old cached entries may provide only old_id or a name.
                meta = whitelist.get(str(entry.get("id") or ""))
                candidates = names.get(entry["name"], set())
                if meta is not None:
                    voteable_id = meta.voteable_id
                elif len(candidates) == 1:
                    voteable_id = next(iter(candidates))
            votes = rank_data.get("vote_count", 0)
            first = rank_data.get("favorite_vote_count", 0)
            self.session.add(FinalRanking(
                vote_year=vote_year,
                category=category,
                rank=ordinal,
                display_rank=(
                    entry.get("display_rank") or rank_data.get("rank") or ordinal
                ),
                name=entry["name"],
                vote_count=votes, first_vote_count=first,
                vote_percentage=votes / total_votes if total_votes else 0.0,
                first_vote_percentage=first / votes if votes else 0.0,
                voteable_id=voteable_id,
            ))
        tail_rank = len(entries) + 1
        for ordinal, (voteable_id, name) in enumerate(zero_tail, start=tail_rank):
            self.session.add(FinalRanking(
                vote_year=vote_year, category=category, name=name,
                voteable_id=voteable_id,
                rank=ordinal, display_rank=tail_rank, vote_count=0, first_vote_count=0,
                vote_percentage=0.0, first_vote_percentage=0.0,
            ))
        await self.session.flush()
        return len(entries) + len(zero_tail)

    async def list_candidates(
        self,
        category: str,
        vote_year: int,
        q: str | None = None,
        page: int = 1,
        page_size: int = 50,
    ) -> tuple[list, int]:
        from sqlalchemy import func as sqlfunc
        from src.db_model.candidate import CandidateCharacter, CandidateMusic
        from src.db_model.voteable import VoteableCharacter, VoteableMusic
        from src.db_model.work import Work

        if category == "character":
            model = CandidateCharacter
            vmodel = VoteableCharacter
        else:
            model = CandidateMusic
            vmodel = VoteableMusic

        base = (
            select(
                model.id, model.vote_year, model.voteable_id,
                vmodel.name, vmodel.name_jp, vmodel.type,
                vmodel.first_appearance,
                Work.id, Work.name, Work.type, model.sort_order,
            )
            .outerjoin(vmodel, model.voteable_id == vmodel.id)
            .outerjoin(Work, vmodel.work_id == Work.id)
            .where(model.vote_year == vote_year)
        )
        if q:
            base = base.where(vmodel.name.ilike(f"%{q}%"))

        total = (await self.session.execute(
            select(sqlfunc.count()).select_from(base.subquery())
        )).scalar_one()
        rows = (await self.session.execute(
            base.order_by(vmodel.name)
            .offset((page - 1) * page_size)
            .limit(page_size)
        )).all()
        # Return as list of dicts with joined data
        items = [
            {
                "id": r[0], "vote_year": r[1], "voteable_id": r[2],
                "name": r[3], "name_jp": r[4] or "",
                "type": r[5] or "", "first_appearance": r[6],
                "work_id": r[7], "work_name": r[8] or "",
                "work_type": r[9] or "",
                "sort_order": r[10],
            }
            for r in rows
        ]
        return items, total

    async def candidate_import_context(
        self, category: str, vote_year: int, ids: list[int],
    ) -> tuple[dict[int, dict], dict[int, int | None]]:
        from src.db_model.voteable import VoteableCharacter, VoteableMusic
        from src.db_model.work import Work

        model = self._candidate_model(category)
        vmodel = VoteableCharacter if category == "character" else VoteableMusic
        rows = (await self.session.execute(
            select(vmodel.id, vmodel.name, Work.name)
            .outerjoin(Work, vmodel.work_id == Work.id).where(vmodel.id.in_(ids))
        )).all()
        objects = {r[0]: {"name": r[1], "work_name": r[2]} for r in rows}
        candidates = dict((await self.session.execute(
            select(model.voteable_id, model.sort_order).where(
                model.vote_year == vote_year, model.voteable_id.in_(ids),
            )
        )).all())
        return objects, candidates

    async def delete_candidate(self, candidate_id: int, category: str) -> bool:
        from sqlalchemy import delete
        from src.db_model.candidate import CandidateCharacter, CandidateMusic

        model = CandidateCharacter if category == "character" else CandidateMusic
        result = await self.session.execute(
            delete(model).where(model.id == candidate_id)
        )
        await self.session.commit()
        return result.rowcount > 0

    async def update_candidate(
        self, candidate_id: int, category: str, fields: dict
    ) -> str:
        """Update one candidate row. Returns 'ok' / 'not_found' / 'conflict'.

        After voteable refactor, only voteable_id is writable.
        Conflict: another candidate in same vote_year already has target voteable_id.
        """
        model = CandidateCharacter if category == "character" else CandidateMusic
        valid_cols = {
            c.key for c in model.__table__.columns if c.key not in ("id", "vote_year")
        }
        row = (await self.session.execute(
            select(model).where(model.id == candidate_id)
        )).scalar_one_or_none()
        if row is None:
            return "not_found"

        from src.apps.admin.candidate_service import validate_items
        from src.db_model.voteable import VoteableCharacter, VoteableMusic

        valid, rejected = validate_items(category, [{
            **fields, "voteable_id": fields.get("voteable_id", row.voteable_id),
        }])
        if rejected:
            return "invalid_fields"
        cleaned = {k: int(v) for k, v in valid[0].items() if k != "line"}
        if "sort_order" in fields and (fields["sort_order"] is None
                                       or str(fields["sort_order"]).strip() == ""):
            cleaned["sort_order"] = None
        vmodel = VoteableCharacter if category == "character" else VoteableMusic
        if await self.session.get(vmodel, cleaned["voteable_id"]) is None:
            return "invalid_fields"

        new_voteable_id = cleaned.get("voteable_id")
        if new_voteable_id is not None:
            new_vid = int(new_voteable_id)
            if new_vid != row.voteable_id:
                dup = (await self.session.execute(
                    select(model).where(
                        model.vote_year == row.vote_year,
                        model.voteable_id == new_vid,
                        model.id != candidate_id,
                    )
                )).scalar_one_or_none()
                if dup is not None:
                    return "conflict"

        for k, v in cleaned.items():
            if k in valid_cols:
                setattr(row, k, v)
        await self.session.commit()
        return "ok"

    # ── merge / dedup (B-040) ────────────────────────────────────────────────

    @staticmethod
    def _candidate_model(category: str):
        from src.db_model.candidate import CandidateCharacter, CandidateMusic
        return CandidateCharacter if category == "character" else CandidateMusic

    async def set_merged_into(
        self, candidate_id: int, category: str, target_id: int | None
    ) -> str:
        """Point a candidate at a canonical one (or clear it). Returns status."""
        model = self._candidate_model(category)
        row = (await self.session.execute(
            select(model).where(model.id == candidate_id)
        )).scalar_one_or_none()
        if row is None:
            return "not_found"
        if target_id is not None:
            target = (await self.session.execute(
                select(model).where(model.id == target_id)
            )).scalar_one_or_none()
            if target is None:
                return "target_not_found"
            if target_id == candidate_id:
                return "self"
        if hasattr(row, "merged_into"):
            row.merged_into = target_id
        await self.session.commit()
        return "ok"

    async def list_merges(self, category: str, vote_year: int) -> list[dict]:
        """After voteable refactor: merge_into column removed. Returns empty."""
        return []

    async def auto_merge(self, category: str, vote_year: int) -> int:
        """Detect + apply name-based merges for a year. Returns merges applied.

        Note: candidate tables have UNIQUE(vote_year, name), so exact-name
        duplicates cannot coexist — this is a no-op under the current schema,
        wired for cross-source dedup / future constraint relaxation.
        """
        from src.apps.admin.candidate_merge import detect_merges

        model = self._candidate_model(category)
        rows = (await self.session.execute(
            select(model).where(model.vote_year == vote_year)
        )).scalars().all()
        # After voteable refactor, name/album columns no longer exist on candidate.
        # Use getattr to avoid AttributeError; auto-merge is a no-op.
        dicts = [
            {
                "id": r.id, "vote_year": r.vote_year,
                "name": getattr(r, "name", ""),
                "album": getattr(r, "album", None),
            }
            for r in rows
        ]
        merges = detect_merges(category, dicts)
        # merged_into column removed after voteable refactor — skip assignment
        by_id = {r.id: r for r in rows}
        for dup_id, canonical_id in merges:
            if dup_id in by_id and hasattr(by_id[dup_id], "merged_into"):
                by_id[dup_id].merged_into = canonical_id
        if merges:
            await self.session.commit()
        return len(merges)
