"""Scope reviews in place and track administrative dispositions."""

import sqlalchemy as sa
from alembic import op

revision = "0033_election_disposition_audit"
down_revision = "0032_cross_stage_identity"
branch_labels = None
depends_on = None


def upgrade() -> None:
    # Freeze the legacy assignment at election 12, independent of future app settings.
    op.add_column("voter_review", sa.Column("vote_year", sa.Integer(), nullable=False,
                                           server_default="12"))
    op.add_column("voter_review", sa.Column("actor_id", sa.String(128)))
    op.alter_column("voter_review", "vote_year", server_default=None)
    op.drop_constraint("voter_review_pkey", "voter_review", type_="primary")
    op.create_primary_key("voter_review_pkey", "voter_review", ["vote_year", "user_id"])
    op.create_index("ix_voter_review_year_status", "voter_review", ["vote_year", "status"])

    op.create_table(
        "voter_exclusion",
        sa.Column("vote_year", sa.Integer(), primary_key=True),
        sa.Column("user_id", sa.String(64), primary_key=True),
        sa.Column("excluded", sa.Boolean(), nullable=False),
        sa.Column("reason_code", sa.String(64)),
        sa.Column("note", sa.Text()),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.Column("actor_id", sa.String(128)),
    )
    op.create_index("ix_voter_exclusion_active", "voter_exclusion", ["vote_year", "user_id"],
                    postgresql_where=sa.text("excluded IS TRUE"))
    op.create_table(
        "admin_audit_log",
        sa.Column("id", sa.String(36), primary_key=True),
        sa.Column("occurred_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.Column("request_id", sa.String(128)),
        sa.Column("actor_kind", sa.String(16), nullable=False),
        sa.Column("actor_id", sa.String(128), nullable=False),
        sa.Column("action", sa.String(48), nullable=False),
        sa.Column("vote_year", sa.Integer()),
        sa.Column("target_type", sa.String(32), nullable=False),
        sa.Column("target_id", sa.String(255), nullable=False),
        sa.Column("before_state", sa.JSON()),
        sa.Column("after_state", sa.JSON()),
        sa.Column("reason_code", sa.String(64)),
        sa.Column("note", sa.Text()),
    )
    op.create_index("ix_admin_audit_year_time", "admin_audit_log", ["vote_year", "occurred_at"])
    op.create_index("ix_admin_audit_target_time", "admin_audit_log",
                    ["target_type", "target_id", "occurred_at"])
    op.create_index("ix_admin_audit_actor_time", "admin_audit_log", ["actor_id", "occurred_at"])
    op.execute("""
        CREATE FUNCTION reject_admin_audit_mutation() RETURNS trigger LANGUAGE plpgsql AS $$
        BEGIN
            RAISE EXCEPTION 'admin_audit_log is append-only';
        END $$""")
    op.execute("""
        CREATE TRIGGER admin_audit_append_only BEFORE UPDATE OR DELETE OR TRUNCATE
        ON admin_audit_log FOR EACH STATEMENT EXECUTE FUNCTION reject_admin_audit_mutation()
    """)
    op.create_table(
        "result_disposition_revision",
        sa.Column("vote_year", sa.Integer(), primary_key=True, autoincrement=False),
        sa.Column("revision", sa.BigInteger(), nullable=False, server_default="0"),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
    )


def downgrade() -> None:
    op.execute("LOCK TABLE voter_review IN ACCESS EXCLUSIVE MODE")
    op.execute("""
        DO $$ BEGIN
            IF EXISTS (SELECT user_id FROM voter_review GROUP BY user_id HAVING count(*) > 1) THEN
                RAISE EXCEPTION 'Cannot downgrade: multiple election reviews per user';
            END IF;
        END $$""")
    op.drop_index("ix_voter_review_year_status", table_name="voter_review")
    op.drop_constraint("voter_review_pkey", "voter_review", type_="primary")
    op.create_primary_key("voter_review_pkey", "voter_review", ["user_id"])
    op.drop_column("voter_review", "vote_year")
    op.drop_column("voter_review", "actor_id")
    op.drop_table("result_disposition_revision")
    op.drop_table("admin_audit_log")
    op.execute("DROP FUNCTION reject_admin_audit_mutation()")
    op.drop_table("voter_exclusion")
