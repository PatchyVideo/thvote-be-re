"""Submit data access objects."""

import json
from dataclasses import dataclass
from datetime import datetime, timezone

from sqlalchemy import RowMapping, case, desc, func, literal, or_, select, union_all
from sqlalchemy.ext.asyncio import AsyncSession

from src.apps.admin.disposition import AdminPrincipal, SHARED_ADMIN, commit_disposition
from src.apps.result.eligibility import excluded_user_ids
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

    @staticmethod
    def _latest_flags(model, year: int):
        return select(
            model.vote_id, model.invalidated,
            func.row_number().over(
                partition_by=model.vote_id,
                order_by=(func.coalesce(model.attempt, 0).desc(),
                          model.created_at.desc(), model.id.desc()),
            ).label("position"),
        ).where(model.vote_year == year).subquery()

    @classmethod
    def _eligible_nominators(cls, year: int):
        raw = cls._latest_flags(RawDojinSubmit, year)
        voided = select(raw.c.vote_id).where(
            raw.c.position == 1, raw.c.invalidated.is_(True)
        )
        n = DojinNomination
        return (
            (n.vote_year == year) & n.slot.is_not(None)
            & n.vote_id.not_in(excluded_user_ids(year)) & n.vote_id.not_in(voided)
        )

    async def get_statistics(self) -> dict[str, int]:
        """Use only the latest valid snapshot, preserving the legacy paper counter."""
        def voters(model, category: str):
            raw = self._latest_flags(model, self.vote_year)
            return select(raw.c.vote_id, literal(category).label("category")).where(
                raw.c.position == 1, raw.c.invalidated.is_(False),
            )

        live = union_all(
            voters(RawCharacterSubmit, "character"), voters(RawMusicSubmit, "music"),
            voters(RawCPSubmit, "cp"), voters(RawPaperSubmit, "paper"),
        ).subquery()
        counts = await self.session.execute(select(
            func.count(func.distinct(live.c.vote_id)).label("num_user"),
            func.count(func.distinct(live.c.vote_id)).filter(
                live.c.category != "paper"
            ).label("num_finished_voting"),
            func.count().filter(live.c.category == "paper").label("num_finished_paper"),
            func.count().filter(live.c.category == "character").label("num_character"),
            func.count().filter(live.c.category == "music").label("num_music"),
            func.count().filter(live.c.category == "cp").label("num_cp"),
        ).where(live.c.vote_id.not_in(excluded_user_ids(self.vote_year))))
        dojin = await self.session.scalar(select(
            func.count(func.distinct(DojinNomination.vote_id))
        ).where(self._eligible_nominators(self.vote_year)))
        return {**counts.mappings().one(), "num_dojin": dojin or 0}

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
        *, vote_year: int, actor: AdminPrincipal = SHARED_ADMIN,
    ) -> bool:
        n = DojinNomination
        row = await self.session.scalar(select(n).where(
            n.id == nom_id, n.vote_year == vote_year, n.slot.is_not(None),
        ).with_for_update().execution_options(populate_existing=True))
        if row is None:
            return False
        before = {"status": row.status, "reject_reason": row.reject_reason}
        row.status = status
        row.reviewed_by = reviewed_by
        row.reviewed_at = datetime.now(timezone.utc)
        row.reject_reason = reject_reason
        # Nomination approval changes the live list, not the computed rankings.
        await commit_disposition(
            self.session, actor, action="approve" if status == "approved" else "reject",
            year=vote_year, target_type="dojin_nomination", target_id=str(nom_id),
            before=before, after={"user_id": row.vote_id, "status": status,
                                  "reject_reason": reject_reason},
            note=reject_reason, revisions=set(),
        )
        return True

    async def list_approved_nominations(
        self, page: int, page_size: int, *, vote_year: int,
    ) -> list:
        n = DojinNomination
        # Unresolved scraper IDs can still be approved manually: group those by URL.
        base = (
            select(
                n.udid, func.min(n.title).label("title"), func.min(n.url).label("url"),
                func.min(n.author).label("author"),
                func.count(func.distinct(n.vote_id)).label("cnt"),
            )
            .where(
                n.status == "approved", self._eligible_nominators(vote_year),
            )
            .group_by(n.udid, case((n.udid.is_(None), n.url)))
            .order_by(func.min(n.id))
        )
        return list((await self.session.execute(
            base.offset((page - 1) * page_size).limit(page_size)
        )).all())
