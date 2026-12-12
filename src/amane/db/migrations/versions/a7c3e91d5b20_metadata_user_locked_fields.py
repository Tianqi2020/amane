"""metadata user_locked_fields: 记下哪些锁是用户加的 (界面设锁 / 手改写入 / 选来源保持锁定).

旧 NFO 导入不再加锁; 重导与带旧 NFO 的刮削解开「不是用户加的」锁, 判断靠这一列、``field_sources`` 的 manual 与 MANUAL 判定行.
已有的锁没有记录 (当时没留): 不回填, 重导时按导入锁处理.

Revision ID: a7c3e91d5b20
Revises: e1f4a9c7b3d2
Create Date: 2026-12-12 12:00:00.000000
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision: str = "a7c3e91d5b20"
down_revision: str | None = "e1f4a9c7b3d2"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    # 直接 ADD COLUMN: batch 重建会丢掉表达式索引 ix_metadata_number (COLLATE NOCASE), 见 e4f7dd7d4711.
    op.add_column(
        "metadata", sa.Column("user_locked_fields", sa.JSON(), nullable=False, server_default=sa.text("'[]'"))
    )


def downgrade() -> None:
    with op.batch_alter_table("metadata") as batch_op:
        batch_op.drop_column("user_locked_fields")
    op.drop_index("ix_metadata_number", table_name="metadata")
    op.create_index("ix_metadata_number", "metadata", [sa.text("number COLLATE NOCASE")], unique=True)
