"""unmask_records append only

Revision ID: a3a27748cb40
Revises: 88252ef6b046
Create Date: 2026-12-09 21:18:45.706416
"""

from collections.abc import Sequence

import sqlalchemy as sa
import sqlmodel
from alembic import op

# revision identifiers, used by Alembic.
revision: str = "a3a27748cb40"
down_revision: str | None = "88252ef6b046"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    # autogenerate 还报了 facet_dedup_reviews / schedules / tasks 的枚举列与 metadata 两个表达式索引, 是 SQLite 反射的误报, 已删.
    # updated_at 改名为 created_at: 原来每部每字段一行、重刮整行替换, 写入时间就是这行的创建时间.
    # 直连 ALTER: SQLite 的表重建无法重命名列, 而改名本身可以就地完成.
    op.alter_column("unmask_records", "updated_at", new_column_name="created_at", existing_type=sa.DateTime())
    with op.batch_alter_table("unmask_records") as batch_op:
        batch_op.add_column(
            sa.Column("original_hash", sqlmodel.sql.sqltypes.AutoString(), server_default="", nullable=False)
        )
        batch_op.add_column(
            sa.Column("code_version", sqlmodel.sql.sqltypes.AutoString(), server_default="", nullable=False)
        )
        batch_op.add_column(sa.Column("superseded_at", sqlmodel.sql.sqltypes.UTCDateTime(), nullable=True))
        batch_op.drop_constraint("uq_unmask_records_metadata_field", type_="unique")
        batch_op.create_index(op.f("ix_unmask_records_superseded_at"), ["superseded_at"], unique=False)
    # 每部每字段至多一条当前行 (部分唯一索引, 已取代的不算).
    op.create_index(
        "uq_unmask_records_current",
        "unmask_records",
        ["metadata_id", "field"],
        unique=True,
        sqlite_where=sa.text("superseded_at IS NULL"),
    )


def downgrade() -> None:
    # 旧结构每部每字段只有一行: 回退只留当前有效的行, 已被取代的历史随之删掉.
    op.execute("DELETE FROM unmask_records WHERE superseded_at IS NOT NULL")
    op.drop_index("uq_unmask_records_current", table_name="unmask_records")
    with op.batch_alter_table("unmask_records") as batch_op:
        batch_op.drop_index(op.f("ix_unmask_records_superseded_at"))
        batch_op.create_unique_constraint("uq_unmask_records_metadata_field", ["metadata_id", "field"])
        batch_op.drop_column("superseded_at")
        batch_op.drop_column("code_version")
        batch_op.drop_column("original_hash")
    op.alter_column("unmask_records", "created_at", new_column_name="updated_at", existing_type=sa.DateTime())
