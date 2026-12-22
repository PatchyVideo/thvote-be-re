"""Add optional within-work order without assigning positions to existing characters."""

import sqlalchemy as sa
from alembic import op

revision = "0034_character_appearance_order"
down_revision = "0033_election_disposition_audit"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "voteable_character",
        sa.Column(
            "appearance_order", sa.Integer(),
            sa.CheckConstraint(
                "appearance_order >= 0", name="ck_character_appearance_order",
            ),
            nullable=True,
        ),
    )


def downgrade() -> None:
    op.drop_column("voteable_character", "appearance_order")
