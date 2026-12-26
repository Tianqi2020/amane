"""(fork) tasks created_at index

Revision ID: 277e6c1b5c9d
Revises: b7f41c9a2e60
Create Date: 2026-12-25 23:09:25.501026

- 任务列表默认按 created_at 倒序取一页; 没有索引时每次把整张表连同结果列读一遍再排序, 任务越多越慢.
- 单列 ``(created_at DESC)`` 已足够: 索引条目尾部自带 rowid 升序, 正好是 ``ORDER BY created_at DESC, id ASC``.
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision: str = "277e6c1b5c9d"
down_revision: str | None = "b7f41c9a2e60"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    # 带方向的索引 SQLite 无法反射, autogenerate 生成不出来, 须手写.
    op.execute(sa.text("CREATE INDEX ix_tasks_created_at ON tasks (created_at DESC)"))


def downgrade() -> None:
    op.drop_index("ix_tasks_created_at", table_name="tasks")
