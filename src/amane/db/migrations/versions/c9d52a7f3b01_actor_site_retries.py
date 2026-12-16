"""actor_site_retries: 演员站点请求失败后定时重排的次数 (每位演员每站最多 3 次)

Revision ID: c9d52a7f3b01
Revises: b8c41f6e2a90
Create Date: 2026-12-16 16:00:00.000000
"""

from collections.abc import Sequence

import sqlalchemy as sa
import sqlmodel
from alembic import op

# revision identifiers, used by Alembic.
revision: str = "c9d52a7f3b01"
down_revision: str | None = "b8c41f6e2a90"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "actor_site_retries",
        sa.Column("actor_id", sa.Integer(), nullable=False),
        sa.Column("site", sqlmodel.sql.sqltypes.AutoString(), nullable=False),
        sa.Column("retries", sa.Integer(), nullable=False),
        sa.Column("last_retry_at", sqlmodel.sql.sqltypes.UTCDateTime(), nullable=False),
        sa.ForeignKeyConstraint(["actor_id"], ["actors.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("actor_id", "site"),
    )


def downgrade() -> None:
    op.drop_table("actor_site_retries")
