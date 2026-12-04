from __future__ import annotations

from datetime import datetime

from sqlalchemy import (
    CheckConstraint, DateTime, Index, Integer, String, Text,
    UniqueConstraint, func, text,
)
from sqlalchemy.orm import Mapped, mapped_column

from .base import Base


class DojinNomination(Base):
    """二创提名审核记录。

    每条提名一行,带审核状态。raw_dojin 仍保留原始留档,本表是可审核视图。
    slot 1..5 表示该届当前提名；slot NULL 表示撤下记录，
    vote_year NULL 表示尚未归届的旧数据。UDID 仅在同届当前槽位内去重。
    """

    __tablename__ = "dojin_nomination"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    vote_id: Mapped[str] = mapped_column(String(255), nullable=False, index=True)
    vote_year: Mapped[int | None] = mapped_column(Integer, nullable=True)
    slot: Mapped[int | None] = mapped_column(Integer, nullable=True)
    udid: Mapped[str | None] = mapped_column(String(255), nullable=True, index=True)
    url: Mapped[str] = mapped_column(Text, nullable=False)
    title: Mapped[str] = mapped_column(String(512), nullable=False, default="")
    author: Mapped[str] = mapped_column(String(512), nullable=False, default="")
    dojin_type: Mapped[str] = mapped_column(String(32), nullable=False, default="")
    image_url: Mapped[str | None] = mapped_column(Text, nullable=True)
    reason: Mapped[str | None] = mapped_column(Text, nullable=True)
    publish_date: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    status: Mapped[str] = mapped_column(String(16), nullable=False, default="pending")
    reject_reason: Mapped[str | None] = mapped_column(String(512), nullable=True)
    reviewed_by: Mapped[str | None] = mapped_column(String(64), nullable=True)
    reviewed_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )

    __table_args__ = (
        CheckConstraint(
            "slot IS NULL OR (vote_year IS NOT NULL AND slot BETWEEN 1 AND 5)",
            name="ck_dojin_nomination_slot",
        ),
        UniqueConstraint(
            "vote_year", "vote_id", "slot", name="uq_dojin_nomination_year_voter_slot"
        ),
        Index(
            "uq_dojin_nomination_year_voter_udid_active",
            "vote_year", "vote_id", "udid",
            unique=True,
            postgresql_where=text("slot IS NOT NULL AND udid IS NOT NULL"),
            sqlite_where=text("slot IS NOT NULL AND udid IS NOT NULL"),
        ),
    )
