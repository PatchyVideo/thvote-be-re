"""Store tied display ranks separately from unique archive ordinals."""

from alembic import op
import sqlalchemy as sa

revision = "0025"
down_revision = "0024"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("final_ranking", sa.Column("display_rank", sa.Integer(), nullable=True))


def downgrade() -> None:
    op.drop_column("final_ranking", "display_rank")
