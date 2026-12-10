"""organize_history: 整理成功后持久留下「视频从哪来」, 供清除源目录里的旧文件

Revision ID: b82ad8446b51
Revises: 7192fb1c478c
Create Date: 2026-12-09 21:48:02.772057
"""

from collections.abc import Sequence

import sqlalchemy as sa
import sqlmodel
from alembic import op

# revision identifiers, used by Alembic.
revision: str = "b82ad8446b51"
down_revision: str | None = "7192fb1c478c"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "organize_history",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("media_file_id", sa.Integer(), nullable=False),
        sa.Column("metadata_id", sa.Integer(), nullable=True),
        sa.Column("number", sqlmodel.sql.sqltypes.AutoString(), nullable=True),
        sa.Column("source_library_id", sa.Integer(), nullable=False),
        sa.Column("source_path", sqlmodel.sql.sqltypes.AutoString(), nullable=False),
        sa.Column("dest_path", sqlmodel.sql.sqltypes.AutoString(), nullable=False),
        sa.Column("dest_library_id", sa.Integer(), nullable=True),
        sa.Column("organized_at", sqlmodel.sql.sqltypes.UTCDateTime(), nullable=False),
        sa.Column("cleaned_at", sqlmodel.sql.sqltypes.UTCDateTime(), nullable=True),
        sa.Column("cleanup_batch", sqlmodel.sql.sqltypes.AutoString(), nullable=True),
        sa.Column("backfilled", sa.Boolean(), server_default="0", nullable=False),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index(op.f("ix_organize_history_media_file_id"), "organize_history", ["media_file_id"], unique=False)
    op.create_index(
        op.f("ix_organize_history_source_library_id"), "organize_history", ["source_library_id"], unique=False
    )


def downgrade() -> None:
    op.drop_index(op.f("ix_organize_history_source_library_id"), table_name="organize_history")
    op.drop_index(op.f("ix_organize_history_media_file_id"), table_name="organize_history")
    op.drop_table("organize_history")
