"""schedule cron_local

Revision ID: f139729271a5
Revises: 4898f6ec5482
Create Date: 2026-12-09 01:13:09.971810
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision: str = "f139729271a5"
down_revision: str | None = "4898f6ec5482"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    # 已有行保持 UTC 口径 (server_default 为假), 不改其 cron 与 next_run.
    with op.batch_alter_table("schedules") as batch_op:
        batch_op.add_column(sa.Column("cron_local", sa.Boolean(), nullable=False, server_default=sa.text("0")))


def downgrade() -> None:
    with op.batch_alter_table("schedules") as batch_op:
        batch_op.drop_column("cron_local")
