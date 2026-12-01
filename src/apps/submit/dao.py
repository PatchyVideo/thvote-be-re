"""Submit data access objects."""

from datetime import datetime, timezone

from sqlalchemy import desc, func, select, union
from sqlalchemy.ext.asyncio import AsyncSession

from src.apps.submit.models import (
    RawCharacterSubmit,
    RawCPSubmit,
    RawDojinSubmit,
    RawMusicSubmit,
    RawPaperSubmit,
)


class SubmitDAO:
    """Data access object for submit operations."""

    def __init__(self, session: AsyncSession):
        self.session = session

    async def _upsert(self, model, data: dict) -> int:
        """Append-only: every submit inserts a new row, never deletes (B-050-后补2).

        Two server-authoritative anti-abuse fields are preserved across attempts:

        - ``attempt`` = previous count + 1 (first submit = 1, each edit = 2, 3…).
          Increments on every submission, immutable once set.
        - ``fill_duration_ms`` = the **first** submit's reported fill time,
          **preserved** on every re-submit. The client sends this session's
          duration, but on an edit we keep the original: the "filled too fast"
          signal lives on the first fill and a later slow/fast edit cannot
          overwrite it. A human's first fill is genuinely slow → never flagged;
          a bot's first fill is ~0 → stays flagged no matter how many times it
          re-submits. Judge on this value directly (no per-attempt exemption).

        Readers (e.g. ComputeDAO._latest_per_vote) take the newest row per vote_id
        by (attempt, created_at, id) order. History rows remain in the table to
        serve real net-delta trend analysis and anti-abuse forensics.
        """
        vote_id = data["vote_id"]
        # Find the newest row for this vote_id to compute next attempt number.
        # Highest attempt = newest (legacy-synced rows carry attempt=NULL).
        prev = (
            await self.session.execute(
                select(model.attempt, model.fill_duration_ms)
                .where(model.vote_id == vote_id)
                .order_by(func.coalesce(model.attempt, 0).desc())
                .limit(1)
            )
        ).first()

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
            "attempt": attempt,
            "created_at": datetime.now(timezone.utc),
            "fill_duration_ms": fill_duration_ms,
        }
        row = model(**row_data)
        self.session.add(row)
        await self.session.commit()
        await self.session.refresh(row)
        return row.id

    async def create_character_submit(self, data: dict) -> int:
        """Upsert a character submit (replace existing for same vote_id)."""
        return await self._upsert(RawCharacterSubmit, data)

    async def get_character_submit(self, vote_id: str) -> dict | None:
        """Get the latest character submit for a vote ID."""
        stmt = (
            select(RawCharacterSubmit)
            .where(RawCharacterSubmit.vote_id == vote_id)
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
            .where(RawMusicSubmit.vote_id == vote_id)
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
            .where(RawCPSubmit.vote_id == vote_id)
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
            .where(RawPaperSubmit.vote_id == vote_id)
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

    async def create_dojin_submit(self, data: dict) -> int:
        """Upsert a dojin submit (replace existing for same vote_id)."""
        return await self._upsert(RawDojinSubmit, data)

    async def get_dojin_submit(self, vote_id: str) -> dict | None:
        """Get the latest dojin submit for a vote ID."""
        stmt = (
            select(RawDojinSubmit)
            .where(RawDojinSubmit.vote_id == vote_id)
            .order_by(
                desc(func.coalesce(RawDojinSubmit.attempt, 0)),
                desc(RawDojinSubmit.created_at),
                desc(RawDojinSubmit.id),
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

    async def has_submit(self, vote_id: str) -> dict[str, bool]:
        """Check if any submits exist for a vote ID."""

        async def _has(model) -> bool:
            stmt = select(model.id).where(model.vote_id == vote_id).limit(1)
            return (await self.session.execute(stmt)).scalar_one_or_none() is not None

        return {
            "characters": await _has(RawCharacterSubmit),
            "musics": await _has(RawMusicSubmit),
            "cps": await _has(RawCPSubmit),
            "papers": await _has(RawPaperSubmit),
            "dojin": await _has(RawDojinSubmit),
        }

    async def get_statistics(self) -> dict[str, int]:
        """Get voting statistics."""

        async def _distinct_count(model) -> int:
            stmt = select(func.count(func.distinct(model.vote_id)))
            return int((await self.session.execute(stmt)).scalar_one() or 0)

        ch = await _distinct_count(RawCharacterSubmit)
        cp = await _distinct_count(RawCPSubmit)
        music = await _distinct_count(RawMusicSubmit)
        dojin = await _distinct_count(RawDojinSubmit)

        paper = await _distinct_count(RawPaperSubmit)

        q_vote = union(
            select(RawCharacterSubmit.vote_id),
            select(RawCPSubmit.vote_id),
            select(RawMusicSubmit.vote_id),
        ).subquery()
        vote_users = (
            await self.session.execute(select(func.count()).select_from(q_vote))
        ).scalar_one()

        q_user = union(
            select(RawCharacterSubmit.vote_id),
            select(RawCPSubmit.vote_id),
            select(RawMusicSubmit.vote_id),
            select(RawPaperSubmit.vote_id),
        ).subquery()
        all_users = (
            await self.session.execute(select(func.count()).select_from(q_user))
        ).scalar_one()

        return {
            "num_user": int(all_users or 0),
            "num_finished_paper": paper,
            "num_finished_voting": int(vote_users or 0),
            "num_character": ch,
            "num_cp": cp,
            "num_music": music,
            "num_dojin": dojin,
        }

    # ── nomination (dojin review) + questionnaire gate ──────────────────────

    async def latest_paper_json(self, vote_id: str) -> str | None:
        """Latest **non-voided** legacy ``raw_paper`` payload for this voter.

        The row must also carry real content — the caller decides that with
        ``SubmitValidator.is_paper_meaningful``; here we only skip rows the
        admin voided (R-03: voided / empty legacy papers must not keep
        unlocking voting).  ``raw_paper`` has no ``vote_year`` column, so
        cross-year filtering is not possible without a schema change.
        """
        stmt = (
            select(RawPaperSubmit.papers_json)
            .where(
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

    async def nomination_exists(self, vote_id: str, udid: str) -> bool:
        from src.db_model.dojin_nomination import DojinNomination

        stmt = select(DojinNomination.id).where(
            DojinNomination.vote_id == vote_id,
            DojinNomination.udid == udid,
        )
        return (await self.session.execute(stmt)).scalar_one_or_none() is not None

    async def create_nomination(self, row: dict) -> int:
        from src.db_model.dojin_nomination import DojinNomination

        obj = DojinNomination(**row)
        self.session.add(obj)
        await self.session.commit()
        await self.session.refresh(obj)
        return obj.id

    async def list_nominations(
        self, status: str | None, page: int, page_size: int
    ) -> tuple[list, int]:
        from src.db_model.dojin_nomination import DojinNomination

        q = select(DojinNomination)
        if status and status != "all":
            q = q.where(DojinNomination.status == status)
        total = (await self.session.execute(
            select(func.count()).select_from(q.subquery())
        )).scalar_one()
        rows = (await self.session.execute(
            q.order_by(desc(DojinNomination.created_at))
            .offset((page - 1) * page_size)
            .limit(page_size)
        )).scalars().all()
        return rows, total

    async def set_nomination_status(
        self,
        nom_id: int,
        status: str,
        reviewed_by: str,
        reject_reason: str | None,
    ) -> bool:
        from datetime import datetime, timezone

        from src.db_model.dojin_nomination import DojinNomination

        row = (await self.session.execute(
            select(DojinNomination).where(DojinNomination.id == nom_id)
        )).scalar_one_or_none()
        if row is None:
            return False
        row.status = status
        row.reviewed_by = reviewed_by
        row.reject_reason = reject_reason
        row.reviewed_at = datetime.now(timezone.utc)
        await self.session.commit()
        return True

    async def list_approved_nominations(
        self, page: int, page_size: int
    ) -> list:
        """Approved nominations deduped by udid with nomination_count."""
        from src.db_model.dojin_nomination import DojinNomination

        base = (
            select(
                DojinNomination.udid,
                func.min(DojinNomination.title).label("title"),
                func.min(DojinNomination.url).label("url"),
                func.min(DojinNomination.author).label("author"),
                func.count(func.distinct(DojinNomination.vote_id)).label("cnt"),
            )
            .where(DojinNomination.status == "approved")
            .group_by(DojinNomination.udid)
        )
        rows = (await self.session.execute(
            base.offset((page - 1) * page_size).limit(page_size)
        )).all()
        return rows
