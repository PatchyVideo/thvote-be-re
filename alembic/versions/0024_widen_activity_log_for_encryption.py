"""0024 widen activity_log PII columns to TEXT for DEK encryption (H-5).

AES-256-GCM + base64 ``enc:v1:...`` ciphertexts exceed the original
``target_phone VARCHAR(32)`` and ``requester_ip VARCHAR(64)`` widths.
Widening the five PII-bearing text columns to ``TEXT`` is metadata-only in
PostgreSQL, preserves existing plaintext rows, and lets new writes store
encrypted values under the shared PII DEK.

Downgrade is intentionally a no-op: shrinking columns back to VARCHAR(32/64)
would fail once any encrypted row is written.
"""

from alembic import op
import sqlalchemy as sa

revision = "0024"
down_revision = "0023"
branch_labels = None
depends_on = None

_COLUMNS = (
    "target_email",
    "target_phone",
    "old_value",
    "new_value",
    "requester_ip",
)


def upgrade() -> None:
    bind = op.get_bind()
    if bind.dialect.name != "postgresql":
        return
    inspector = sa.inspect(bind)
    if "activity_log" not in inspector.get_table_names():
        return
    existing = {col["name"] for col in inspector.get_columns("activity_log")}
    for col in _COLUMNS:
        if col in existing:
            op.execute(f"ALTER TABLE activity_log ALTER COLUMN {col} TYPE TEXT")


def downgrade() -> None:
    # Irreversible on purpose: encrypted enc:v1:... values exceed VARCHAR(32/64).
    pass
