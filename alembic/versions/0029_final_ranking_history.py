"""Merge the two archive/catalog heads and preserve historical ratios."""

from alembic import op
import sqlalchemy as sa

revision = "0029_final_ranking_history"
down_revision = ("0025", "0028_character_color")
branch_labels = None
depends_on = None


def upgrade() -> None:
    for name in ("vote_percentage", "first_vote_percentage"):
        op.add_column("final_ranking", sa.Column(name, sa.Double(), nullable=True))


def downgrade() -> None:
    op.drop_column("final_ranking", "first_vote_percentage")
    op.drop_column("final_ranking", "vote_percentage")
