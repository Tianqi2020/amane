"""metadata_variant

Revision ID: d0a4b621e0f5
Revises: 8c353bc6807f
Create Date: 2026-12-08 21:10:00.000000

同号可以是两部不同的片: 条目加 ``variant`` 列 (空串是主条目, 即现有全部条目), 唯一索引改为
``(number COLLATE NOCASE, variant)``. 只加列、换索引, 不改任何已有行.
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision: str = "d0a4b621e0f5"
down_revision: str | None = "8c353bc6807f"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    # 直接 ADD COLUMN: batch 重建会反射并重写表达式索引 ix_metadata_number (COLLATE NOCASE), 丢失大小写不敏感唯一.
    op.add_column("metadata", sa.Column("variant", sa.String(), nullable=False, server_default=sa.text("''")))
    op.drop_index("ix_metadata_number", table_name="metadata")
    op.execute(sa.text("CREATE UNIQUE INDEX ix_metadata_number ON metadata (number COLLATE NOCASE, variant)"))


def downgrade() -> None:
    # 回到只按番号唯一前, 同号的非主条目必须先没有; 有就让降级失败, 不静默删数据.
    bind = op.get_bind()
    extra = bind.execute(sa.text("SELECT COUNT(*) FROM metadata WHERE variant <> ''")).scalar()
    if extra:
        raise RuntimeError(f"仍有 {extra} 个同号拆出的条目 (variant 非空), 降级会丢失它们; 请先合并或删除")
    op.drop_index("ix_metadata_number", table_name="metadata")
    # batch 删列会重建表并丢失表达式索引, 重建后再按原定义恢复.
    with op.batch_alter_table("metadata") as batch_op:
        batch_op.drop_column("variant")
    op.execute(sa.text("CREATE UNIQUE INDEX ix_metadata_number ON metadata (number COLLATE NOCASE)"))
    # batch 重建会把 DESC 反射丢掉, 按 6c9faa1bab67 的原定义重建.
    op.execute(sa.text("DROP INDEX IF EXISTS ix_metadata_updated_at_id"))
    op.execute(sa.text("CREATE INDEX ix_metadata_updated_at_id ON metadata (updated_at DESC, id)"))
