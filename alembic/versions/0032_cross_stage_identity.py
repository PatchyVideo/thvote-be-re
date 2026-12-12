"""Add a nullable registration IP index. Historical backfill is opt-in."""

import sqlalchemy as sa
from alembic import op

revision = "0032_cross_stage_identity"
down_revision = "0031_security_event"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("user", sa.Column("register_ip_idx", sa.LargeBinary(), nullable=True))
    op.create_index("ix_user_register_ip_idx", "user", ["register_ip_idx"])


def downgrade() -> None:
    op.drop_index("ix_user_register_ip_idx", table_name="user")
    op.drop_column("user", "register_ip_idx")
