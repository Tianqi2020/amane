"""drop media file subtitle in name column

Revision ID: 191de1bfc67b
Revises: cdcad1ca2a6f
Create Date: 2026-12-12 19:54:57.516097

中字只认判为中文的外挂字幕, 文件名里的标记不再算: 删掉 `has_subtitle_in_name`.
`has_external_subtitle` 的口径从「有关联字幕」改为「有判为中文的关联字幕」, 存量值没有读过字幕正文, 一律清为假;
判定需要读磁盘, 迁移内不做 (见 d9dec3f83da7), 由库扫描与文件登记按新口径写回
(`src/amane/handlers/_common.py::judge_external_subtitle`).
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision: str = "191de1bfc67b"
down_revision: str | None = "cdcad1ca2a6f"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.execute("UPDATE media_files SET has_external_subtitle = 0")
    with op.batch_alter_table("media_files") as batch_op:
        batch_op.drop_index(op.f("ix_media_files_has_subtitle_in_name"))
        batch_op.drop_column("has_subtitle_in_name")


def downgrade() -> None:
    with op.batch_alter_table("media_files") as batch_op:
        batch_op.add_column(sa.Column("has_subtitle_in_name", sa.Boolean(), nullable=False, server_default=sa.false()))
        batch_op.create_index(op.f("ix_media_files_has_subtitle_in_name"), ["has_subtitle_in_name"], unique=False)
