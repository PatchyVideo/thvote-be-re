"""Questionnaire domain DAO — structure tables + paper_answer."""
from __future__ import annotations

from collections import Counter
from dataclasses import dataclass
from datetime import datetime

from sqlalchemy import delete, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from src.apps.submit.audit import commit_submission
from src.apps.submit.locking import lock_active_voter
from src.db_model.questionnaire_def import (
    OptionDef,
    PaperAnswer,
    QuestionDef,
    QuestionGroupDef,
    QuestionnaireDef,
)


def _row_to_dict(obj) -> dict:
    """ORM row → plain dict with datetime → ISO string conversion."""
    out = {}
    for c in obj.__table__.columns:
        v = getattr(obj, c.key)
        if isinstance(v, datetime):
            v = v.isoformat()
        out[c.key] = v
    return out


def latest_batch(rows: list) -> list:
    """append-only 批次选择:取最大 attempt 批;全 NULL(0017 前存量)整组返回。"""
    attempts = [r.attempt for r in rows if r.attempt is not None]
    if not attempts:
        return list(rows)
    top = max(attempts)
    return [r for r in rows if r.attempt == top]


def effective_latest_batch(rows: list) -> list:
    """Select latest first; a voided snapshot never falls back to an older one."""
    batch = latest_batch(rows)
    return [] if any(r.invalidated for r in batch) else batch


@dataclass(frozen=True)
class AnswerSubmissionResult:
    changed: bool
    attempt: int


class QuestionnaireDAO:
    def __init__(self, session: AsyncSession) -> None:
        self.session = session

    async def count_submitters(self, vote_year: int) -> int:
        """Saved submitters, including incomplete/voided snapshots; not eligibility."""
        return (await self.session.execute(
            select(func.count(func.distinct(PaperAnswer.vote_id)))
            .where(PaperAnswer.vote_year == vote_year)
        )).scalar_one()

    async def load_structure_rows(
        self,
    ) -> tuple[list, list, list, list]:
        """Return (questionnaires, groups, questions, options) as dict lists."""
        qns = (await self.session.execute(
            select(QuestionnaireDef)
        )).scalars().all()
        qn_dicts = [_row_to_dict(q) for q in qns]
        qn_ids = [q["id"] for q in qn_dicts]
        if not qn_ids:
            return [], [], [], []

        groups = (await self.session.execute(
            select(QuestionGroupDef).where(
                QuestionGroupDef.questionnaire_id.in_(qn_ids)
            )
        )).scalars().all()
        group_dicts = [_row_to_dict(g) for g in groups]
        group_ids = [g["id"] for g in group_dicts]

        questions = []
        if group_ids:
            questions = (await self.session.execute(
                select(QuestionDef).where(QuestionDef.group_id.in_(group_ids))
            )).scalars().all()
        question_dicts = [_row_to_dict(q) for q in questions]
        question_ids = [q["id"] for q in question_dicts]

        options = []
        if question_ids:
            options = (await self.session.execute(
                select(OptionDef).where(OptionDef.question_id.in_(question_ids))
            )).scalars().all()
        option_dicts = [_row_to_dict(o) for o in options]

        return qn_dicts, group_dicts, question_dicts, option_dicts

    async def replace_answers(
        self, vote_id: str, vote_year: int, rows: list[dict]
    ) -> AnswerSubmissionResult:
        """整卷替换(调用方语义):底层为 append-only 批次存储(B-050-后补2)。

        不再删除旧行——新提交的所有行归入一个新批次
        (attempt = 该 vote_id/vote_year 已有的最大 attempt + 1;首批为 1),
        历史批次保留供审计/趋势分析,读方(get_answers/load_questionnaire_votes)
        经 latest_batch 只取最新批。
        """
        await lock_active_voter(self.session, vote_id)
        # Latest snapshot only, including voided batches so attempts remain monotonic.
        prev = (await self.session.execute(
            select(func.max(PaperAnswer.attempt)).where(
                PaperAnswer.vote_id == vote_id,
                PaperAnswer.vote_year == vote_year,
            )
        )).scalar_one_or_none()
        latest = (await self.session.scalars(
            select(PaperAnswer).where(
                PaperAnswer.vote_id == vote_id,
                PaperAnswer.vote_year == vote_year,
                PaperAnswer.attempt == prev,
            ).execution_options(populate_existing=True)
        )).all()

        def content(row: dict) -> tuple:
            return (
                row["questionnaire_id"], row["group_id"],
                row.get("active_question_id"),
                tuple(sorted(row.get("selected_option_ids") or [])),
                row.get("input_text") or "",
            )

        unchanged = False
        if latest and not any(row.invalidated for row in latest):
            try:
                unchanged = Counter(map(content, rows)) == Counter(
                    content(_row_to_dict(r)) for r in latest
                )
            except (TypeError, ValueError):
                # Legacy malformed rows must not prevent a valid resubmission.
                unchanged = False
        if unchanged:
            attempt = prev or 0  # Legacy rows without a batch number.
        else:
            attempt = (prev or 0) + 1
            self.session.add_all(
                PaperAnswer(
                    vote_id=vote_id, vote_year=vote_year, attempt=attempt, **row
                )
                for row in rows
            )
        await commit_submission(
            self.session, changed=not unchanged, attempt=attempt or None
        )
        return AnswerSubmissionResult(changed=not unchanged, attempt=attempt)

    async def get_answers(
        self, vote_id: str, vote_year: int, *, effective: bool = False,
    ) -> list[dict]:
        rows = (await self.session.execute(
            select(PaperAnswer).where(
                PaperAnswer.vote_id == vote_id,
                PaperAnswer.vote_year == vote_year,
            ).execution_options(populate_existing=True)
        )).scalars().all()
        batch = effective_latest_batch(rows) if effective else latest_batch(rows)
        return [_row_to_dict(r) for r in batch]

    async def _delete_all_structure(self) -> None:
        """Delete all questionnaires and their descendants (year-less structure)."""
        existing = (await self.session.execute(
            select(QuestionnaireDef.id)
        )).scalars().all()
        if not existing:
            return
        group_ids = (await self.session.execute(
            select(QuestionGroupDef.id).where(
                QuestionGroupDef.questionnaire_id.in_(existing)
            )
        )).scalars().all()
        question_ids = []
        if group_ids:
            question_ids = (await self.session.execute(
                select(QuestionDef.id).where(QuestionDef.group_id.in_(group_ids))
            )).scalars().all()
        if question_ids:
            await self.session.execute(
                delete(OptionDef).where(OptionDef.question_id.in_(question_ids))
            )
            await self.session.execute(
                delete(QuestionDef).where(QuestionDef.id.in_(question_ids))
            )
        if group_ids:
            await self.session.execute(
                delete(QuestionGroupDef).where(QuestionGroupDef.id.in_(group_ids))
            )
        await self.session.execute(
            delete(QuestionnaireDef).where(QuestionnaireDef.id.in_(existing))
        )

    async def replace_structure_tree(self, tree: dict) -> int:
        """Replace the whole structure from a {"questionnaires":[...]} tree.

        Inserts hierarchically: each parent is flushed to obtain its
        autoincrement id, then children are wired to that id. Explicit ids in
        the tree are honored (preserves related/mutex cross-references); when
        absent, the DB assigns ids. Returns the questionnaire count.
        """
        from src.apps.questionnaire.code_validation import validate_tree_codes

        tree = validate_tree_codes(tree)
        await self._delete_all_structure()
        count = 0
        for qn in tree.get("questionnaires", []):
            if not isinstance(qn, dict):
                continue
            qn_kwargs = {
                "key": qn.get("key", ""),
                "title": qn.get("title", ""),
                "introduction": qn.get("introduction", ""),
                "category": qn.get("category", "main"),
                "required": bool(qn.get("required", False)),
                "order": qn.get("order", 0),
            }
            if qn.get("id") is not None:
                qn_kwargs["id"] = qn["id"]
            qobj = QuestionnaireDef(**qn_kwargs)
            self.session.add(qobj)
            await self.session.flush()
            count += 1
            for g in qn.get("questionGroups", []):
                g_kwargs = {
                    "questionnaire_id": qobj.id,
                    "order": g.get("order", 0),
                    "hidden_by_default": bool(g.get("hiddenByDefault", False)),
                }
                if g.get("id") is not None:
                    g_kwargs["id"] = g["id"]
                gobj = QuestionGroupDef(**g_kwargs)
                self.session.add(gobj)
                await self.session.flush()
                for q in g.get("questions", []):
                    q_kwargs = {
                        "group_id": gobj.id,
                        "type": q.get("type", "Single"),
                        "content": q.get("content", ""),
                        "introduction": q.get("introduction", ""),
                        "order": q.get("order", 0),
                        "max_input_len": q.get("maxInputLen", 1000),
                        "code": q.get("code"),
                    }
                    if q.get("id") is not None:
                        q_kwargs["id"] = q["id"]
                    quobj = QuestionDef(**q_kwargs)
                    self.session.add(quobj)
                    await self.session.flush()
                    for o in q.get("options", []):
                        o_kwargs = {
                            "question_id": quobj.id,
                            "content": o.get("content", ""),
                            "related_question_ids": o.get("relatedQuestionIds") or [],
                            "mutex_option_ids": o.get("mutexOptionIds") or [],
                            "option_group": o.get("optionGroup", 0),
                            "order": o.get("order", 0),
                            "code": o.get("code"),
                        }
                        if o.get("id") is not None:
                            o_kwargs["id"] = o["id"]
                        self.session.add(OptionDef(**o_kwargs))
        await self.session.commit()
        return count
