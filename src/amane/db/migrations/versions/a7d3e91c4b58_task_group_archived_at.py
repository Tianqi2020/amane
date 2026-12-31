"""task group archived_at: 清除后只剩有意保留任务的请求组改为归档, 不再删组行

Revision ID: a7d3e91c4b58
Revises: 63ffca581517
Create Date: 2026-12-16 12:00:00.000000
"""

from collections.abc import Sequence

import sqlalchemy as sa
import sqlmodel
from alembic import op

# revision identifiers, used by Alembic.
revision: str = "a7d3e91c4b58"
down_revision: str | None = "63ffca581517"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column("task_groups", sa.Column("archived_at", sqlmodel.sql.sqltypes.UTCDateTime(), nullable=True))


def downgrade() -> None:
    # (fork) 原生 DROP COLUMN, 不用 batch 整表重建: 重建靠反射, 会丢掉 ``task_groups.id`` 的 AUTOINCREMENT
    op.drop_column("task_groups", "archived_at")
