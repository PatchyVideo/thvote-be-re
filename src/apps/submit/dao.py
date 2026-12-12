"""Submit data access objects."""

import json
from dataclasses import dataclass
from datetime import datetime, timezone

from sqlalchemy import RowMapping, case, desc, func, or_, select, union, update
from sqlalchemy.ext.asyncio import AsyncSession

from src.apps.submit.audit import commit_submission
from src.apps.submit.locking import lock_active_voter
from src.apps.submit.models import (
    RawCharacterSubmit,
    RawCPSubmit,
    RawDojinSubmit,
    RawMusicSubmit,
    RawPaperSubmit,
)
from src.common.config import get_settings
from src.db_model.dojin_nomination import DojinNomination
from src.db_model.user import User


@dataclass(frozen=True)
class RawSubmissionResult:
    changed: bool
    attempt: int | None  # Historical raw rows can have no attempt.
    row_id: int


class SubmitDAO:
    """Data access object for submit operations."""

    def __init__(self, session: AsyncSession, vote_year: int | None = None):
        self.session = session
        self.vote_year = get_settings().vote_year if vote_year is None else vote_year

    async def _upsert(self, model, data: dict) -> int:
        await lock_active_voter(self.session, data["vote_id"])
        result = await self._append_raw(model, data)
        await commit_submission(
            self.session,
            changed=result.changed,
            attempt=result.attempt,
            row_id=result.row_id,
        )
        return result.row_id

    async def _append_raw(
        self, model, data: dict, *, unchanged: bool = True,
    ) -> RawSubmissionResult:
        """Append-only: changed submissions insert a new row, never delete (B-050-后补2).

        Two server-authoritative anti-abuse fields are preserved across attempts:

        - ``attempt`` = previous count + 1 (first submit = 1, each edit = 2, 3…).
          Increments on every changed submission, immutable once set.
        - ``fill_duration_ms`` = the **first** submit's reported fill time,
          **preserved** on every re-submit. The client sends this session's
          duration, but on an edit we keep the original: the "filled too fast"
          signal lives on the first fill and a later slow/fast edit cannot
          overwrite it. A human's first fill is genuinely slow → never flagged;
          a bot's first fill is ~0 → stays flagged no matter how many times it
          re-submits. Judge on this value directly (no per-attempt exemption).

        Readers take the newest row per vote_year/vote_id
        by (attempt, created_at, id) order. History rows remain in the table to
        serve real net-delta trend analysis and anti-abuse forensics.
        """
        vote_id = data["vote_id"]
        # Find the newest row for this vote_id to compute next attempt number.
        # Highest attempt = newest (legacy-synced rows carry attempt=NULL).
        prev = (
            await self.session.execute(
                select(model)
                .where(model.vote_year == self.vote_year, model.vote_id == vote_id)
                .order_by(func.coalesce(model.attempt, 0).desc(),
                          model.created_at.desc(), model.id.desc())
                .limit(1).execution_options(populate_existing=True)
            )
        ).scalars().first()

        if prev is not None and not prev.invalidated and unchanged:
            if await self._same_content(model, prev, data):
                return RawSubmissionResult(False, prev.attempt, prev.id)

        if prev is None or prev.attempt is None:
            # No prior submit (or only legacy rows) → this IS the first submit.
            attempt = 1
            fill_duration_ms = data.get("fill_duration_ms")
        else:
            attempt = prev.attempt + 1
            fill_duration_ms = prev.fill_duration_ms  # preserve first (even NULL)

        # Server-authoritative timestamp: never trust a client-supplied created_at.
        row_data = {
            **data,
            "vote_year": self.vote_year,
            "attempt": attempt,
            "created_at": datetime.now(timezone.utc),
            "fill_duration_ms": fill_duration_ms,
        }
        row = model(**row_data)
        self.session.add(row)
        await self.session.flush()
        return RawSubmissionResult(True, attempt, row.id)

    async def _same_content(self, model, prev, data: dict) -> bool:
        if model is RawPaperSubmit:
            try:
                return (
                    json.dumps(json.loads(prev.papers_json), sort_keys=True)
                    == json.dumps(json.loads(data["papers_json"]), sort_keys=True)
                )
            except (TypeError, ValueError):
                return False
        if model is RawDojinSubmit:
            return prev.payload == data["payload"]
        # Client telemetry is outside the payload. The common exact-retry
        # case needs no second candidate query; alias comparison does.
        if (
            json.dumps(prev.payload, sort_keys=True)
            == json.dumps(data["payload"], sort_keys=True)
        ):
            return True
        from src.apps.result.whitelist import load_whitelist_db

        category = "music" if model is RawMusicSubmit else "character"
        whitelist = await load_whitelist_db(self.session, category, self.vote_year)
        keys = ("id_a", "id_b", "id_c", "active") if model is RawCPSubmit else ("id",)

        def normalized(payload: list) -> list:
            if not isinstance(payload, list) or not all(
                isinstance(item, dict) for item in payload
            ):
                raise TypeError("Malformed historical payload")
            for item in payload:
                if any(item.get(key) is not None and not isinstance(item[key], str)
                       for key in keys):
                    raise TypeError("Malformed historical candidate ID")
                if (
                    item.get("first") is not None
                    and not isinstance(item["first"], bool)
                ):
                    raise TypeError("Malformed historical preference")
                if (
                    item.get("reason") is not None
                    and not isinstance(item["reason"], str)
                ):
                    raise TypeError("Malformed historical reason")
            return [
                (
                    tuple(whitelist.canonical(item.get(key)) or item.get(key)
                          for key in keys),
                    item.get("reason") or "",
                    bool(item.get("first")),
                )
                for item in payload
            ]

        try:
            return normalized(prev.payload) == normalized(data["payload"])
        except (AttributeError, TypeError):
            # A malformed historical payload is not equivalent to a valid retry.
            return False

    async def create_character_submit(self, data: dict) -> int:
        """Upsert a character submit (replace existing for same vote_id)."""
        return await self._upsert(RawCharacterSubmit, data)

    async def get_character_submit(self, vote_id: str) -> dict | None:
        """Get the latest character submit for a vote ID."""
        stmt = (
            select(RawCharacterSubmit)
            .where(RawCharacterSubmit.vote_year == self.vote_year,
                   RawCharacterSubmit.vote_id == vote_id)
            .order_by(
                desc(func.coalesce(RawCharacterSubmit.attempt, 0)),
                desc(RawCharacterSubmit.created_at),
                desc(RawCharacterSubmit.id),
            )
            .limit(1)
        )
        row = (await self.session.execute(stmt)).scalars().first()
        if row:
            return {
                "payload": row.payload,
                "vote_id": row.vote_id,
                "attempt": row.attempt,
                "created_at": row.created_at,
                "user_ip": row.user_ip,
                "additional_fingreprint": row.additional_fingreprint,
            }
        return None

    async def create_music_submit(self, data: dict) -> int:
        """Upsert a music submit (replace existing for same vote_id)."""
        return await self._upsert(RawMusicSubmit, data)

    async def get_music_submit(self, vote_id: str) -> dict | None:
        """Get the latest music submit for a vote ID."""
        stmt = (
            select(RawMusicSubmit)
            .where(RawMusicSubmit.vote_year == self.vote_year,
                   RawMusicSubmit.vote_id == vote_id)
            .order_by(
                desc(func.coalesce(RawMusicSubmit.attempt, 0)),
                desc(RawMusicSubmit.created_at),
                desc(RawMusicSubmit.id),
            )
            .limit(1)
        )
        row = (await self.session.execute(stmt)).scalars().first()
        if row:
            return {
                "payload": row.payload,
                "vote_id": row.vote_id,
                "attempt": row.attempt,
                "created_at": row.created_at,
                "user_ip": row.user_ip,
                "additional_fingreprint": row.additional_fingreprint,
            }
        return None

    async def create_cp_submit(self, data: dict) -> int:
        """Upsert a CP submit (replace existing for same vote_id)."""
        return await self._upsert(RawCPSubmit, data)

    async def get_cp_submit(self, vote_id: str) -> dict | None:
        """Get the latest CP submit for a vote ID."""
        stmt = (
            select(RawCPSubmit)
            .where(RawCPSubmit.vote_year == self.vote_year,
                   RawCPSubmit.vote_id == vote_id)
            .order_by(
                desc(func.coalesce(RawCPSubmit.attempt, 0)),
                desc(RawCPSubmit.created_at),
                desc(RawCPSubmit.id),
            )
            .limit(1)
        )
        row = (await self.session.execute(stmt)).scalars().first()
        if row:
            return {
                "payload": row.payload,
                "vote_id": row.vote_id,
                "attempt": row.attempt,
                "created_at": row.created_at,
                "user_ip": row.user_ip,
                "additional_fingreprint": row.additional_fingreprint,
            }
        return None

    async def create_paper_submit(self, data: dict) -> int:
        """Upsert a paper submit (replace existing for same vote_id)."""
        return await self._upsert(RawPaperSubmit, data)

    async def get_paper_submit(self, vote_id: str) -> dict | None:
        """Get the latest paper submit for a vote ID."""
        stmt = (
            select(RawPaperSubmit)
            .where(RawPaperSubmit.vote_year == self.vote_year,
                   RawPaperSubmit.vote_id == vote_id)
            .order_by(
                desc(func.coalesce(RawPaperSubmit.attempt, 0)),
                desc(RawPaperSubmit.created_at),
                desc(RawPaperSubmit.id),
            )
            .limit(1)
        )
        row = (await self.session.execute(stmt)).scalars().first()
        if row:
            return {
                "papers_json": row.papers_json,
                "vote_id": row.vote_id,
                "attempt": row.attempt,
                "created_at": row.created_at,
                "user_ip": row.user_ip,
                "additional_fingreprint": row.additional_fingreprint,
            }
        return None

    async def current_nominations(
        self, vote_id: str, vote_year: int, *, for_update: bool = False,
    ) -> list[DojinNomination]:
        if for_update:
            await lock_active_voter(self.session, vote_id)
        query = select(DojinNomination).where(
            DojinNomination.vote_id == vote_id, DojinNomination.vote_year == vote_year,
            DojinNomination.slot.is_not(None),
        ).order_by(DojinNomination.slot)
        if for_update:
            query = query.with_for_update().execution_options(populate_existing=True)
        return list((await self.session.scalars(query)).all())

    async def save_nomination_ballot(
        self, current: list[DojinNomination], desired: list[DojinNomination],
        archive: dict,
    ) -> None:
        await lock_active_voter(self.session, archive["vote_id"])
        if current != desired:
            # Free old positions first so swapping two approved rows keeps their IDs.
            for row in current:
                row.slot = None
            await self.session.flush()
            for slot, row in enumerate(desired, start=1):
                row.slot = slot
                self.session.add(row)
        result = await self._append_raw(
            RawDojinSubmit, archive, unchanged=current == desired,
        )
        await commit_submission(
            self.session,
            changed=result.changed,
            attempt=result.attempt,
            row_id=result.row_id,
        )

    async def latest_dojin_metadata(
        self, vote_id: str, vote_year: int,
    ) -> RowMapping | None:
        query = select(
            RawDojinSubmit.attempt, RawDojinSubmit.created_at,
        ).where(
            RawDojinSubmit.vote_id == vote_id, RawDojinSubmit.vote_year == vote_year,
        ).order_by(
            desc(func.coalesce(RawDojinSubmit.attempt, 0)),
            RawDojinSubmit.created_at.desc(), RawDojinSubmit.id.desc(),
        ).limit(1)
        return (await self.session.execute(query)).mappings().first()

    async def has_submit(self, vote_id: str) -> dict[str, bool]:
        """Check if any submits exist for a vote ID."""

        async def _has(model) -> bool:
            stmt = select(model.id).where(
                model.vote_year == self.vote_year, model.vote_id == vote_id,
            ).limit(1)
            return (await self.session.execute(stmt)).scalar_one_or_none() is not None

        return {
            "characters": await _has(RawCharacterSubmit),
            "musics": await _has(RawMusicSubmit),
            "cps": await _has(RawCPSubmit),
            "papers": await _has(RawPaperSubmit),
            "dojin": bool(await self.current_nominations(
                vote_id, self.vote_year
            )),
        }

    async def get_statistics(self) -> dict[str, int]:
        """Public participation totals exclude accounts removed since submitting."""
        removed = select(User.id).where(User.removed.is_(True))

        async def _distinct_count(model) -> int:
            stmt = select(func.count(func.distinct(model.vote_id))).where(
                model.vote_year == self.vote_year, model.vote_id.not_in(removed)
            )
            return int((await self.session.execute(stmt)).scalar_one() or 0)

        ch = await _distinct_count(RawCharacterSubmit)
        cp = await _distinct_count(RawCPSubmit)
        music = await _distinct_count(RawMusicSubmit)
        dojin = await self.session.scalar(
            select(func.count(func.distinct(DojinNomination.vote_id))).where(
                DojinNomination.vote_year == self.vote_year,
                DojinNomination.slot.is_not(None),
                DojinNomination.vote_id.not_in(removed),
            )
        )

        paper = await _distinct_count(RawPaperSubmit)

        def voters(model):
            return select(model.vote_id).where(model.vote_year == self.vote_year)

        categories = [voters(RawCharacterSubmit), voters(RawCPSubmit),
                      voters(RawMusicSubmit)]
        q_vote = union(*categories).subquery()
        vote_users = await self.session.scalar(
            select(func.count()).select_from(q_vote)
            .where(q_vote.c.vote_id.not_in(removed))
        )
        q_user = union(*categories, voters(RawPaperSubmit)).subquery()
        all_users = (
            await self.session.execute(
                select(func.count()).select_from(q_user)
                .where(q_user.c.vote_id.not_in(removed))
            )
        ).scalar_one()

        return {
            "num_user": int(all_users or 0),
            "num_finished_paper": paper,
            "num_finished_voting": int(vote_users or 0),
            "num_character": ch,
            "num_cp": cp,
            "num_music": music,
            "num_dojin": int(dojin or 0),
        }

    # ── nomination (dojin review) + questionnaire gate ──────────────────────

    async def latest_paper_json(self, vote_id: str) -> str | None:
        """Latest **non-voided** legacy ``raw_paper`` payload for this voter.

        The row must also carry real content — the caller decides that with
        ``SubmitValidator.is_paper_meaningful``; here we only skip rows the
        admin voided (R-03: voided / empty legacy papers must not keep
        unlocking voting).
        """
        stmt = (
            select(RawPaperSubmit.papers_json)
            .where(
                RawPaperSubmit.vote_year == self.vote_year,
                RawPaperSubmit.vote_id == vote_id,
                RawPaperSubmit.invalidated.is_(False),
            )
            .order_by(
                desc(func.coalesce(RawPaperSubmit.attempt, 0)),
                RawPaperSubmit.created_at.desc(),
                RawPaperSubmit.id.desc(),
            )
            .limit(1)
        )
        return (await self.session.execute(stmt)).scalar_one_or_none()

    async def list_nominations(
        self, status: str | None, page: int, page_size: int,
        *, vote_year: int, scope: str = "current",
    ) -> tuple[list[DojinNomination], int]:
        n = DojinNomination
        if scope == "legacy":
            condition = n.vote_year.is_(None)
        elif scope == "history":
            condition = n.vote_year.is_not(None) & or_(
                n.vote_year != vote_year, n.slot.is_(None)
            )
        elif scope == "current":
            condition = (n.vote_year == vote_year) & n.slot.is_not(None)
        else:
            raise ValueError("Unknown nomination scope")
        query = select(n).where(condition)
        if status and status != "all":
            query = query.where(n.status == status)
        total = await self.session.scalar(
            select(func.count()).select_from(query.subquery())
        )
        rows = await self.session.scalars(
            query.order_by(n.created_at.desc(), n.id.desc())
            .offset((page - 1) * page_size).limit(page_size)
        )
        return list(rows), int(total or 0)

    async def set_nomination_status(
        self, nom_id: int, status: str, reviewed_by: str, reject_reason: str | None,
        *, vote_year: int,
    ) -> bool:
        n = DojinNomination
        updated = await self.session.scalar(update(n).where(
            n.id == nom_id, n.vote_year == vote_year, n.slot.is_not(None),
        ).values(status=status, reviewed_by=reviewed_by, reject_reason=reject_reason,
                 reviewed_at=datetime.now(timezone.utc)).returning(n.id))
        await self.session.commit()
        return updated is not None

    async def list_approved_nominations(
        self, page: int, page_size: int, *, vote_year: int,
    ) -> list:
        n = DojinNomination
        removed = select(User.id).where(User.removed.is_(True))
        # Unresolved scraper IDs can still be approved manually: group those by URL.
        base = (
            select(
                n.udid, func.min(n.title).label("title"), func.min(n.url).label("url"),
                func.min(n.author).label("author"),
                func.count(func.distinct(n.vote_id)).label("cnt"),
            )
            .where(
                n.status == "approved", n.vote_year == vote_year,
                n.slot.is_not(None), n.vote_id.not_in(removed),
            )
            .group_by(n.udid, case((n.udid.is_(None), n.url)))
            .order_by(func.min(n.id))
        )
        return list((await self.session.execute(
            base.offset((page - 1) * page_size).limit(page_size)
        )).all())
