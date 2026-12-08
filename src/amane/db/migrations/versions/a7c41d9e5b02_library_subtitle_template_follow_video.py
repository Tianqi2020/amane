"""library subtitle template follows video

Revision ID: a7c41d9e5b02
Revises: b550255e252f
Create Date: 2026-12-08 22:00:00.000000
"""

from collections.abc import Sequence

from alembic import op
from sqlalchemy import text

# revision identifiers, used by Alembic.
revision: str = "a7c41d9e5b02"
down_revision: str | None = "b550255e252f"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

# 字面量写死: 迁移的依据不随应用常量再改而变.
_OLD = "{link_dir}/{raw_srt_name}.{ext}"
_NEW = "{link_dir}/{video_name}{srt_suffix}.{ext}"


def upgrade() -> None:
    """只改恰为旧默认的字幕模板; 自定义值与 NULL (回退内置默认, 已是新默认) 不动."""
    op.get_bind().execute(
        text("UPDATE libraries SET subtitle_template = :new WHERE subtitle_template = :old"), {"new": _NEW, "old": _OLD}
    )


def downgrade() -> None:
    op.get_bind().execute(
        text("UPDATE libraries SET subtitle_template = :old WHERE subtitle_template = :new"), {"new": _NEW, "old": _OLD}
    )
