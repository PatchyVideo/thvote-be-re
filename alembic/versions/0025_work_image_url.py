"""Add a nullable cover URL to the work catalog."""

from alembic import op
import sqlalchemy as sa

revision = "0025_work_image_url"
down_revision = "0024"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("work", sa.Column("image_url", sa.Text(), nullable=True))


def downgrade() -> None:
    op.drop_column("work", "image_url")
