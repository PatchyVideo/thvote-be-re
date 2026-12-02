"""Unit & SQLite tests for activity_log DEK encryption (H-5)."""

from __future__ import annotations

import pytest
from cryptography.exceptions import InvalidTag
from sqlalchemy import select
from sqlalchemy.ext.asyncio import (
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)

from src.apps.admin.service import AdminService
from src.apps.user.dao import (
    ActivityLogDAO,
    decrypt_activity_field,
)
from src.common.crypto import (
    TEXT_CIPHERTEXT_PREFIX,
    aad_for,
    decrypt_text,
    encrypt_text,
)
from src.db_model.activity_log import ActivityLog
from src.db_model.base import Base


def test_encrypt_decrypt_text_roundtrip_and_aad_binding() -> None:
    aad = aad_for("activity_log", "target_email", "send_email")
    ct = encrypt_text("alice@example.com", aad)
    assert ct is not None
    assert ct.startswith(TEXT_CIPHERTEXT_PREFIX)
    assert "alice@example.com" not in ct
    assert decrypt_text(ct, aad) == "alice@example.com"

    # Idempotent if already encrypted
    assert encrypt_text(ct, aad) == ct

    # Legacy plaintext passes through unchanged
    assert decrypt_text("203.0.113.5", aad) == "203.0.113.5"
    assert decrypt_text(None, aad) is None

    # Wrong AAD (different column/event) is rejected
    wrong_aad = aad_for("activity_log", "requester_ip", "send_email")
    with pytest.raises(InvalidTag):
        decrypt_text(ct, wrong_aad)


@pytest.mark.asyncio
async def test_activity_log_dao_encrypts_pii_and_admin_decrypts() -> None:
    engine = create_async_engine("sqlite+aiosqlite:///:memory:", future=True)
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    maker = async_sessionmaker(
        bind=engine, class_=AsyncSession, expire_on_commit=False
    )

    try:
        dao = ActivityLogDAO(maker)
        await dao.write(
            event_type="update_phone",
            user_id="u-1",
            target_phone="13800138000",
            target_email="alice@example.com",
            old_value="13900139000",
            new_value="13800138000",
            requester_ip="203.0.113.42",
        )

        # Insert a legacy plaintext row directly to verify backward compatibility
        async with maker() as s:
            s.add(
                ActivityLog(
                    event_type="voter_login",
                    user_id="u-legacy",
                    requester_ip="198.51.100.7",
                )
            )
            await s.commit()

        # Raw DB row must never hold plaintext PII
        async with maker() as s:
            row = (
                await s.execute(
                    select(ActivityLog).where(ActivityLog.user_id == "u-1")
                )
            ).scalar_one()

        for col, expected in (
            ("target_phone", "13800138000"),
            ("target_email", "alice@example.com"),
            ("old_value", "13900139000"),
            ("new_value", "13800138000"),
            ("requester_ip", "203.0.113.42"),
        ):
            stored = getattr(row, col)
            assert stored is not None
            assert stored.startswith(TEXT_CIPHERTEXT_PREFIX)
            assert expected not in stored
            assert decrypt_activity_field(col, row.event_type, stored) == expected

        # AdminService.list_activity_logs transparently decrypts encrypted IPs
        # and passes legacy plaintext IPs through untouched.
        async with maker() as s:
            admin = AdminService(
                compute_service=None,  # type: ignore[arg-type]
                compute_dao=None,  # type: ignore[arg-type]
                session=s,
            )
            result = await admin.list_activity_logs(
                user_id=None, action=None, since=None, page=1, page_size=10
            )
        by_user = {item.user_id: item.requester_ip for item in result["items"]}
        assert by_user["u-1"] == "203.0.113.42"
        assert by_user["u-legacy"] == "198.51.100.7"
    finally:
        await engine.dispose()
