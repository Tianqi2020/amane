"""(fork, Q556) ``media_files`` 记「文件标记还没校正成」

Revision ID: c556e1a4b8d2
Revises: c501a7d2e9f4
Create Date: 2026-12-31 00:00:01

只加一列, 旧行取假, 不改任何已有值.
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "c556e1a4b8d2"
down_revision: str | None = "c501a7d2e9f4"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column(
        "media_files", sa.Column("file_marks_pending", sa.Boolean(), server_default=sa.false(), nullable=False)
    )


def downgrade() -> None:
    with op.batch_alter_table("media_files") as batch:
        batch.drop_column("file_marks_pending")
