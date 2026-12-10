"""actor_overview_translations / actor_push_marks: 演员简介译文 (第二层) 与推送摘要

只新增两张表, 不改既有表也不回填: ``actors.overview`` 仍只存站点原文, 现有演员没有译文记录即「还没翻译过」,
由 ``actor_overview_translate`` 任务按需补译. 降级只删这两张表 (第二层数据), 原文与演员档案不受影响.

Revision ID: 8c353bc6807f
Revises: 88252ef6b046
Create Date: 2026-12-10 12:00:00.000000
"""

from collections.abc import Sequence

import sqlalchemy as sa
import sqlmodel
from alembic import op

# revision identifiers, used by Alembic.
revision: str = "8c353bc6807f"
down_revision: str | None = "88252ef6b046"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "actor_overview_translations",
        sa.Column("actor_id", sa.Integer(), nullable=False),
        sa.Column("source_hash", sqlmodel.sql.sqltypes.AutoString(), nullable=False),
        sa.Column("status", sa.Enum("OK", "FAILED", "SKIPPED", name="overviewtranslationstatus"), nullable=False),
        sa.Column("source_lang", sqlmodel.sql.sqltypes.AutoString(), nullable=True),
        sa.Column("translated_text", sa.Text(), nullable=True),
        sa.Column("target_lang", sa.Enum("ZH_CN", "ZH_TW", "JP", "EN", name="language"), nullable=True),
        sa.Column("model", sqlmodel.sql.sqltypes.AutoString(), nullable=True),
        sa.Column("prompt_digest", sqlmodel.sql.sqltypes.AutoString(), nullable=True),
        sa.Column("error_kind", sqlmodel.sql.sqltypes.AutoString(), nullable=True),
        sa.Column("error_status_code", sa.Integer(), nullable=True),
        sa.Column("attempts", sa.Integer(), server_default="0", nullable=False),
        sa.Column("translated_at", sqlmodel.sql.sqltypes.UTCDateTime(), nullable=True),
        sa.Column("created_at", sqlmodel.sql.sqltypes.UTCDateTime(), nullable=False),
        sa.Column("updated_at", sqlmodel.sql.sqltypes.UTCDateTime(), nullable=False),
        sa.ForeignKeyConstraint(["actor_id"], ["actors.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("actor_id", "source_hash"),
    )
    op.create_index(
        op.f("ix_actor_overview_translations_status"), "actor_overview_translations", ["status"], unique=False
    )
    op.create_table(
        "actor_push_marks",
        sa.Column("actor_id", sa.Integer(), nullable=False),
        sa.Column("overview_digest", sqlmodel.sql.sqltypes.AutoString(), nullable=False),
        sa.Column("pushed_at", sqlmodel.sql.sqltypes.UTCDateTime(), nullable=False),
        sa.ForeignKeyConstraint(["actor_id"], ["actors.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("actor_id"),
    )


def downgrade() -> None:
    op.drop_table("actor_push_marks")
    op.drop_index(op.f("ix_actor_overview_translations_status"), table_name="actor_overview_translations")
    op.drop_table("actor_overview_translations")
