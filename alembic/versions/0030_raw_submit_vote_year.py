"""Scope live raw ballots to an election; do not assign a year to legacy rows."""

from alembic import op
import sqlalchemy as sa

revision = "0030_raw_submit_vote_year"
down_revision = "0029_final_ranking_history"
branch_labels = None
depends_on = None

TABLES = ("raw_character", "raw_music", "raw_cp", "raw_paper")


def upgrade() -> None:
    for table in TABLES:
        op.add_column(table, sa.Column("vote_year", sa.Integer(), nullable=True))
        op.drop_index(f"idx_{table}_vote_created", table_name=table)
        op.create_index(f"idx_{table}_year_vote_created", table,
                        ["vote_year", "vote_id", sa.text("created_at DESC")])


def downgrade() -> None:
    for table in TABLES:
        op.drop_index(f"idx_{table}_year_vote_created", table_name=table)
        op.create_index(f"idx_{table}_vote_created", table,
                        ["vote_id", sa.text("created_at DESC")])
        op.drop_column(table, "vote_year")
