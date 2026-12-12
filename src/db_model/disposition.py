"""Per-election eligibility, audit history and result publication revisions."""

from datetime import datetime
from typing import Any
from uuid import uuid4

from sqlalchemy import (
    DDL,
    JSON,
    BigInteger,
    Boolean,
    DateTime,
    Index,
    String,
    Text,
    event,
    func,
    text,
)
from sqlalchemy.orm import Mapped, mapped_column

from .base import Base


class VoterExclusion(Base):
    __tablename__ = "voter_exclusion"
    __table_args__ = (
        Index(
            "ix_voter_exclusion_active",
            "vote_year",
            "user_id",
            postgresql_where=text("excluded IS TRUE"),
            sqlite_where=text("excluded IS 1"),
        ),
    )

    vote_year: Mapped[int] = mapped_column(primary_key=True)
    user_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    excluded: Mapped[bool] = mapped_column(Boolean)
    reason_code: Mapped[str | None] = mapped_column(String(64))
    note: Mapped[str | None] = mapped_column(Text)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )
    actor_id: Mapped[str | None] = mapped_column(String(128))


class AdminAuditLog(Base):
    __tablename__ = "admin_audit_log"
    __table_args__ = (
        Index("ix_admin_audit_year_time", "vote_year", "occurred_at"),
        Index("ix_admin_audit_target_time", "target_type", "target_id", "occurred_at"),
        Index("ix_admin_audit_actor_time", "actor_id", "occurred_at"),
    )

    id: Mapped[str] = mapped_column(
        String(36), primary_key=True, default=lambda: str(uuid4())
    )
    occurred_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )
    request_id: Mapped[str | None] = mapped_column(String(128))
    actor_kind: Mapped[str] = mapped_column(String(16))
    actor_id: Mapped[str] = mapped_column(String(128))
    action: Mapped[str] = mapped_column(String(48))
    vote_year: Mapped[int | None]
    target_type: Mapped[str] = mapped_column(String(32))
    target_id: Mapped[str] = mapped_column(String(255))
    before_state: Mapped[dict[str, Any] | None] = mapped_column(JSON(none_as_null=True))
    after_state: Mapped[dict[str, Any] | None] = mapped_column(JSON(none_as_null=True))
    reason_code: Mapped[str | None] = mapped_column(String(64))
    note: Mapped[str | None] = mapped_column(Text)


# SQLite tests build tables via metadata instead of running PostgreSQL migrations.
for operation in ("UPDATE", "DELETE"):
    event.listen(AdminAuditLog.__table__, "after_create", DDL(
        f"CREATE TRIGGER audit_no_{operation} BEFORE {operation} ON admin_audit_log "
        "BEGIN SELECT RAISE(ABORT, 'admin_audit_log is append-only'); END"
    ).execute_if(dialect="sqlite"))


class ResultDispositionRevision(Base):
    __tablename__ = "result_disposition_revision"

    vote_year: Mapped[int] = mapped_column(primary_key=True, autoincrement=False)
    revision: Mapped[int] = mapped_column(BigInteger, server_default="0")
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )
