"""One immutable result per security-relevant operation."""

from datetime import datetime
from typing import Literal, get_args

from sqlalchemy import JSON, DateTime, Enum, Index, LargeBinary, String, func
from sqlalchemy.orm import Mapped, mapped_column

from .base import Base

Source = Literal["graphql", "rest", "system"]
EventType = Literal[
    "vote_character", "vote_music", "vote_cp", "vote_dojin", "questionnaire_submit",
    "auth_send_code", "auth_login", "auth_register", "auth_captcha", "auth_contact",
    "rate_limit",
]
Outcome = Literal["accepted", "idempotent_noop", "rejected", "failed"]


class SecurityEvent(Base):
    __tablename__ = "security_event"
    __table_args__ = (
        Index("ix_security_user_time", "user_id", "occurred_at"),
        Index("ix_security_year_type_time", "vote_year", "event_type", "occurred_at"),
        Index("ix_security_ip_time", "ip_idx", "occurred_at"),
        Index("ix_security_device_time", "device_id", "occurred_at"),
        Index("ix_security_prefix_time", "ip_prefix", "occurred_at"),
        Index("ix_security_business", "vote_year", "user_id", "business_category",
              "business_attempt"),
    )

    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    occurred_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )
    request_id: Mapped[str | None] = mapped_column(String(128))
    source: Mapped[Source] = mapped_column(Enum(
        *get_args(Source), length=16, name="ck_security_source", native_enum=False,
        create_constraint=True,
    ))
    event_type: Mapped[EventType] = mapped_column(
        Enum(
            *get_args(EventType),
            length=48,
            name="ck_security_event_type",
            native_enum=False,
            create_constraint=True,
        )
    )
    outcome: Mapped[Outcome] = mapped_column(Enum(
        *get_args(Outcome), length=32, name="ck_security_outcome", native_enum=False,
        create_constraint=True,
    ))
    reason_code: Mapped[str | None] = mapped_column(String(64))
    user_id: Mapped[str | None] = mapped_column(String(64))
    vote_year: Mapped[int | None]
    provider: Mapped[str | None] = mapped_column(String(16))
    contact_idx: Mapped[bytes | None] = mapped_column(LargeBinary)
    ip_enc: Mapped[bytes | None] = mapped_column(LargeBinary)
    ip_idx: Mapped[bytes | None] = mapped_column(LargeBinary)
    ip_prefix: Mapped[str | None] = mapped_column(String(64))
    device_id: Mapped[str | None] = mapped_column(String(128))
    client_env: Mapped[dict[str, str] | None] = mapped_column(JSON(none_as_null=True))
    fill_duration_ms: Mapped[int | None]
    business_category: Mapped[str | None] = mapped_column(String(24))
    business_row_id: Mapped[int | None]
    business_attempt: Mapped[int | None]
