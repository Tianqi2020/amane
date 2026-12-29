"""javlibrary diffs: javlibrary_remote / javlibrary_remote_state / watch_marks / javlibrary_decisions

Revision ID: a4d1c7e9b260
Revises: b7c3a91f5d20
Create Date: 2026-12-28 00:00:00.000000

只加新表, 不改已有表与数据.
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "a4d1c7e9b260"
down_revision: str | Sequence[str] | None = "b7c3a91f5d20"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "javlibrary_remote",
        sa.Column("number", sa.String(), nullable=False),
        sa.Column("video_code", sa.String(), nullable=True),
        sa.Column("owned", sa.Boolean(), nullable=False),
        sa.Column("watched", sa.Boolean(), nullable=False),
        sa.Column("wanted", sa.Boolean(), nullable=False),
        sa.Column("first_seen_at", sa.DateTime(), nullable=False),
        sa.Column("last_seen_at", sa.DateTime(), nullable=False),
        sa.PrimaryKeyConstraint("number"),
    )
    op.create_table(
        "javlibrary_remote_state",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("read_at", sa.DateTime(), nullable=False),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_table(
        "watch_marks",
        sa.Column("number", sa.String(), nullable=False),
        sa.Column("from_emby", sa.Boolean(), nullable=False),
        sa.Column("emby_last_played_at", sa.DateTime(), nullable=True),
        sa.Column("emby_seen_at", sa.DateTime(), nullable=True),
        sa.Column("javlibrary_at", sa.DateTime(), nullable=True),
        sa.PrimaryKeyConstraint("number"),
    )
    op.create_table(
        "javlibrary_decisions",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("batch_id", sa.String(), nullable=False),
        sa.Column("number", sa.String(), nullable=False),
        sa.Column("category", sa.String(), nullable=False),
        sa.Column("action", sa.String(), nullable=False),
        sa.Column("decided_at", sa.DateTime(), nullable=False),
        sa.Column("status", sa.String(), nullable=False),
        sa.Column("error", sa.String(), nullable=True),
        sa.Column("finished_at", sa.DateTime(), nullable=True),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index("ix_javlibrary_decisions_batch_id", "javlibrary_decisions", ["batch_id"])
    op.create_index("ix_javlibrary_decisions_number", "javlibrary_decisions", ["number"])
    op.create_index("ix_javlibrary_decisions_status", "javlibrary_decisions", ["status"])


def downgrade() -> None:
    op.drop_index("ix_javlibrary_decisions_status", table_name="javlibrary_decisions")
    op.drop_index("ix_javlibrary_decisions_number", table_name="javlibrary_decisions")
    op.drop_index("ix_javlibrary_decisions_batch_id", table_name="javlibrary_decisions")
    op.drop_table("javlibrary_decisions")
    op.drop_table("watch_marks")
    op.drop_table("javlibrary_remote_state")
    op.drop_table("javlibrary_remote")
