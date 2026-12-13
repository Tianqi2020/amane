"""drop media file subtitle in name column

Revision ID: 191de1bfc67b
Revises: b249b76ba0c9
Create Date: 2026-12-12 19:54:57.516097

中字只认判为中文的外挂字幕, 文件名里的标记不再算: 删掉 `has_subtitle_in_name`.
中字分三层取值, 迁移不动存量: `has_external_subtitle` 仍是「有关联字幕文件」(第一层事实, 存量值原样保留);
新增 `chinese_subtitle` (可空, NULL 为还没判定) 与 `subtitle_judgement` (判定记录 JSON); 生效值是
`coalesce(chinese_subtitle, has_external_subtitle)`, 未判定的行因此沿用旧值.
判定需要读磁盘, 迁移内不做 (见 d9dec3f83da7), 由库扫描与文件登记写入
(`src/amane/handlers/_common.py::judge_external_subtitle`).
降级时重建的 `has_subtitle_in_name` 一律回填 false (文件名标记不再保存, 无从恢复), 判定两列直接删掉.
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision: str = "191de1bfc67b"
down_revision: str | None = "b249b76ba0c9"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    # 分三步: 同一个 batch 里既加列又删列时 SQLite 的表重建会丢掉新列.
    with op.batch_alter_table("media_files") as batch_op:
        batch_op.add_column(sa.Column("chinese_subtitle", sa.Boolean(), nullable=True))
        batch_op.add_column(sa.Column("subtitle_judgement", sa.JSON(), nullable=True))
    op.create_index(op.f("ix_media_files_chinese_subtitle"), "media_files", ["chinese_subtitle"], unique=False)
    with op.batch_alter_table("media_files") as batch_op:
        batch_op.drop_index(op.f("ix_media_files_has_subtitle_in_name"))
        batch_op.drop_column("has_subtitle_in_name")


def downgrade() -> None:
    with op.batch_alter_table("media_files") as batch_op:
        batch_op.add_column(sa.Column("has_subtitle_in_name", sa.Boolean(), nullable=False, server_default=sa.false()))
    op.create_index(op.f("ix_media_files_has_subtitle_in_name"), "media_files", ["has_subtitle_in_name"], unique=False)
    op.drop_index(op.f("ix_media_files_chinese_subtitle"), table_name="media_files")
    with op.batch_alter_table("media_files") as batch_op:
        batch_op.drop_column("subtitle_judgement")
        batch_op.drop_column("chinese_subtitle")
