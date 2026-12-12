"""metadata user_locked_fields: 记下哪些锁是用户加的 (界面设锁 / 手改写入 / 选来源保持锁定).

旧 NFO 导入不再加锁; 重导与带旧 NFO 的刮削解开「没有用户证据」的锁, 判断靠这一列、``field_sources`` 的 manual 与 MANUAL 判定行.
已有的锁没有记录 (当时没留): 不回填, 重导时按没有用户证据处理.

Revision ID: 5d2b8f4a6c19
Revises: a7c3e9d15b42
Create Date: 2026-12-12 12:00:00.000000
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision: str = "5d2b8f4a6c19"
down_revision: str | None = "a7c3e9d15b42"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    # 直接 ADD COLUMN: batch 重建会丢掉表达式索引 ix_metadata_number (number COLLATE NOCASE, variant), 见 e4f7dd7d4711.
    op.add_column(
        "metadata", sa.Column("user_locked_fields", sa.JSON(), nullable=False, server_default=sa.text("'[]'"))
    )


def downgrade() -> None:
    # 直接 DROP COLUMN (SQLite 3.35+, 列上没有索引): 不重建表, 索引原样, 有同号不同 variant 的兄弟条目也不受影响, 见 ce11ed57f4a7.
    op.drop_column("metadata", "user_locked_fields")
