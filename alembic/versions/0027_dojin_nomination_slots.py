"""Scope dojin nominations to voting years and five active slots.

Legacy nominations and raw submissions stay unassigned until explicitly
backfilled. Withdrawn nominations keep their voting year but have no slot.

Revision ID: 0027_dojin_nomination_slots
Revises: 0026_work_cover_backfill
Create Date: 2026-12-04
"""
from __future__ import annotations

from alembic import op
import sqlalchemy as sa

revision = "0027_dojin_nomination_slots"
down_revision = "0026_work_cover_backfill"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("dojin_nomination", sa.Column("vote_year", sa.Integer(), nullable=True))
    op.add_column("dojin_nomination", sa.Column("slot", sa.Integer(), nullable=True))
    op.add_column("raw_dojin", sa.Column("vote_year", sa.Integer(), nullable=True))
    op.create_check_constraint(
        "ck_dojin_nomination_slot",
        "dojin_nomination",
        "slot IS NULL OR (vote_year IS NOT NULL AND slot BETWEEN 1 AND 5)",
    )
    op.create_unique_constraint(
        "uq_dojin_nomination_year_voter_slot",
        "dojin_nomination",
        ["vote_year", "vote_id", "slot"],
    )
    op.create_index(
        "uq_dojin_nomination_year_voter_udid_active",
        "dojin_nomination",
        ["vote_year", "vote_id", "udid"],
        unique=True,
        postgresql_where=sa.text("slot IS NOT NULL AND udid IS NOT NULL"),
        sqlite_where=sa.text("slot IS NOT NULL AND udid IS NOT NULL"),
    )
    op.drop_constraint("uq_dojin_nom_voter_udid", "dojin_nomination", type_="unique")


def downgrade() -> None:
    # Prevent writes between validation and DDL.
    op.execute("LOCK TABLE dojin_nomination, raw_dojin IN ACCESS EXCLUSIVE MODE")
    op.execute("""
        DO $$
        BEGIN
            IF EXISTS (
                SELECT 1 FROM dojin_nomination
                WHERE vote_year IS NOT NULL OR slot IS NOT NULL
            ) OR EXISTS (
                SELECT 1 FROM raw_dojin WHERE vote_year IS NOT NULL
            ) THEN
                RAISE EXCEPTION 'Cannot downgrade: year-scoped dojin data exists';
            END IF;
            IF EXISTS (
                SELECT 1 FROM dojin_nomination
                WHERE udid IS NOT NULL
                GROUP BY vote_id, udid HAVING count(*) > 1
            ) THEN
                RAISE EXCEPTION 'Cannot downgrade: duplicate legacy dojin keys exist';
            END IF;
        END
        $$;
    """)
    op.create_unique_constraint(
        "uq_dojin_nom_voter_udid", "dojin_nomination", ["vote_id", "udid"]
    )
    op.drop_index("uq_dojin_nomination_year_voter_udid_active", table_name="dojin_nomination")
    op.drop_constraint(
        "uq_dojin_nomination_year_voter_slot", "dojin_nomination", type_="unique"
    )
    op.drop_constraint("ck_dojin_nomination_slot", "dojin_nomination", type_="check")
    op.drop_column("raw_dojin", "vote_year")
    op.drop_column("dojin_nomination", "slot")
    op.drop_column("dojin_nomination", "vote_year")
