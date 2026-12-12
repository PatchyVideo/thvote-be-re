"""Append security results separately from business snapshots."""

import sqlalchemy as sa
from alembic import op

revision = "0031_security_event"
down_revision = "0030_raw_submit_vote_year"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "security_event",
        sa.Column("id", sa.String(36), primary_key=True),
        sa.Column("occurred_at", sa.DateTime(timezone=True), nullable=False,
                  server_default=sa.func.now()),
        sa.Column("request_id", sa.String(128)),
        sa.Column("source", sa.String(16), nullable=False),
        sa.Column("event_type", sa.String(48), nullable=False),
        sa.Column("outcome", sa.String(32), nullable=False),
        sa.Column("reason_code", sa.String(64)),
        sa.Column("user_id", sa.String(64)),
        sa.Column("vote_year", sa.Integer()),
        sa.Column("provider", sa.String(16)),
        sa.Column("contact_idx", sa.LargeBinary()),
        sa.Column("ip_enc", sa.LargeBinary()),
        sa.Column("ip_idx", sa.LargeBinary()),
        sa.Column("ip_prefix", sa.String(64)),
        sa.Column("device_id", sa.String(128)),
        sa.Column("client_env", sa.JSON()),
        sa.Column("fill_duration_ms", sa.Integer()),
        sa.Column("business_category", sa.String(24)),
        sa.Column("business_row_id", sa.Integer()),
        sa.Column("business_attempt", sa.Integer()),
        sa.CheckConstraint("source IN ('graphql', 'rest', 'system')", name="ck_security_source"),
        sa.CheckConstraint(
            "event_type IN ('vote_character', 'vote_music', 'vote_cp', 'vote_dojin', "
            "'questionnaire_submit', 'auth_send_code', 'auth_login', 'auth_register', "
            "'auth_captcha', 'auth_contact', 'rate_limit')", name="ck_security_event_type",
        ),
        sa.CheckConstraint(
            "outcome IN ('accepted', 'idempotent_noop', 'rejected', 'failed')",
            name="ck_security_outcome",
        ),
    )
    for name, columns in {
        "user_time": ["user_id", "occurred_at"],
        "year_type_time": ["vote_year", "event_type", "occurred_at"],
        "ip_time": ["ip_idx", "occurred_at"],
        "device_time": ["device_id", "occurred_at"],
        "prefix_time": ["ip_prefix", "occurred_at"],
        "business": ["vote_year", "user_id", "business_category", "business_attempt"],
    }.items():
        op.create_index(f"ix_security_{name}", "security_event", columns)


def downgrade() -> None:
    op.drop_table("security_event")
