"""(fork) 记录分清是谁改的

Revision ID: c41a7d9e2b58
Revises: 277e6c1b5c9d
Create Date: 2026-12-26 00:00:00

只加列、加表, 不改任何旧行 (旧行的 ``operator`` 留空).
"""

from collections.abc import Sequence

import sqlalchemy as sa
import sqlmodel
from alembic import op

# revision identifiers, used by Alembic.
revision: str = "c41a7d9e2b58"
down_revision: str | None = "277e6c1b5c9d"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_COLUMNS: tuple[tuple[str, str], ...] = (
    ("actor_field_reviews", "operator"),
    ("facet_dedup_reviews", "operator"),
    ("facet_rules", "operator"),
    ("genre_mappings", "operator"),
    ("identity_reviews", "operator"),
    ("image_reviews", "operator"),
    ("nfo_field_reviews", "operator"),
    ("processing_holds", "operator"),
    ("processing_holds", "release_operator"),
    ("tag_translations", "operator"),
    ("tasks", "operator"),
)


def upgrade() -> None:
    # 直接 ADD COLUMN, 不走 batch: 不重建表, 旧行一字不动.
    for table, column in _COLUMNS:
        op.add_column(table, sa.Column(column, sqlmodel.sql.sqltypes.AutoString(), nullable=True))
    op.create_table(
        "operation_log",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("at", sqlmodel.sql.sqltypes.UTCDateTime(), nullable=False),
        sa.Column("operator", sqlmodel.sql.sqltypes.AutoString(), nullable=False),
        sa.Column("method", sqlmodel.sql.sqltypes.AutoString(), nullable=False),
        sa.Column("path", sqlmodel.sql.sqltypes.AutoString(), nullable=False),
        sa.Column("route", sqlmodel.sql.sqltypes.AutoString(), nullable=True),
        sa.Column("status", sa.Integer(), nullable=False),
        sa.Column("request_id", sqlmodel.sql.sqltypes.AutoString(), nullable=True),
        sa.Column("duration_ms", sa.Float(), nullable=False),
        sa.Column("client", sqlmodel.sql.sqltypes.AutoString(), nullable=True),
        sa.Column("approval", sqlmodel.sql.sqltypes.AutoString(), nullable=True),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index("ix_operation_log_at", "operation_log", ["at"])
    op.create_index("ix_operation_log_operator", "operation_log", ["operator"])


def downgrade() -> None:
    op.drop_index("ix_operation_log_operator", table_name="operation_log")
    op.drop_index("ix_operation_log_at", table_name="operation_log")
    op.drop_table("operation_log")
    # SQLite 支持直接 DROP COLUMN; batch 重建表会丢掉表达式索引与部分索引.
    for table, column in reversed(_COLUMNS):
        op.drop_column(table, column)
