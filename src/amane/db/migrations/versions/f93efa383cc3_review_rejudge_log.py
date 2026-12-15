"""review rejudge log: 冲突审核「重审」的操作日志表 (review_rejudge_log)

Revision ID: f93efa383cc3
Revises: 64785162b6ad
Create Date: 2026-12-15 11:02:48.762043
"""

from collections.abc import Sequence

import sqlalchemy as sa
import sqlmodel
from alembic import op

# revision identifiers, used by Alembic.
revision: str = "f93efa383cc3"
down_revision: str | None = "64785162b6ad"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "review_rejudge_log",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("task_id", sa.Integer(), nullable=True),
        sa.Column("kind", sqlmodel.sql.sqltypes.AutoString(), nullable=False),
        sa.Column("row_table", sqlmodel.sql.sqltypes.AutoString(), nullable=False),
        sa.Column("row_id", sa.Integer(), nullable=False),
        sa.Column("outcome", sqlmodel.sql.sqltypes.AutoString(), nullable=False),
        sa.Column("reason", sqlmodel.sql.sqltypes.AutoString(), nullable=False),
        sa.Column("before", sa.JSON(), nullable=False),
        sa.Column("after", sa.JSON(), nullable=False),
        sa.Column("follow_ups", sa.JSON(), nullable=False),
        sa.Column("created_at", sqlmodel.sql.sqltypes.UTCDateTime(), nullable=False),
        sa.Column("undone_at", sqlmodel.sql.sqltypes.UTCDateTime(), nullable=True),
        sa.Column("undo_note", sqlmodel.sql.sqltypes.AutoString(), nullable=False),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index("ix_review_rejudge_log_kind_row", "review_rejudge_log", ["kind", "row_id"], unique=False)
    op.create_index("ix_review_rejudge_log_task", "review_rejudge_log", ["task_id"], unique=False)


def downgrade() -> None:
    op.drop_index("ix_review_rejudge_log_task", table_name="review_rejudge_log")
    op.drop_index("ix_review_rejudge_log_kind_row", table_name="review_rejudge_log")
    op.drop_table("review_rejudge_log")
