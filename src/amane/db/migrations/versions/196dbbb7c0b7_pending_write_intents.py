"""(fork) 写外部账号 / 媒体服务器前先记下要写什么: 应答丢失或中断后按现状核实.

Revision ID: 196dbbb7c0b7
Revises: 983a39f34da4
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "196dbbb7c0b7"
down_revision: str | None = "983a39f34da4"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column("javlibrary_sync_entries", sa.Column("owned_pending", sa.Boolean(), nullable=True))
    op.add_column("javlibrary_sync_entries", sa.Column("watched_pending", sa.Boolean(), nullable=True))
    op.add_column("actor_push_marks", sa.Column("pending_digest", sa.String(), nullable=True))


def downgrade() -> None:
    with op.batch_alter_table("actor_push_marks") as batch:
        batch.drop_column("pending_digest")
    with op.batch_alter_table("javlibrary_sync_entries") as batch:
        batch.drop_column("watched_pending")
        batch.drop_column("owned_pending")
