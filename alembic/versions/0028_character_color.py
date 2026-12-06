"""Add optional representative color to canonical characters.

Existing records remain NULL and use the frontend's default palette until curated.

Revision ID: 0028_character_color
Revises: 0027_dojin_nomination_slots
Create Date: 2026-12-05
"""

from alembic import op
import sqlalchemy as sa

revision = "0028_character_color"
down_revision = "0027_dojin_nomination_slots"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "voteable_character",
        sa.Column("representative_color", sa.String(7), nullable=True),
    )


def downgrade() -> None:
    op.drop_column("voteable_character", "representative_color")
