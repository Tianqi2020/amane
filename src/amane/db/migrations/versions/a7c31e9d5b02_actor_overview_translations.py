"""actor_overview_translations: 演员简介的原文与翻译记录 (原文第一层、译文第二层, Actor.overview 为派生显示值)

只新增一张表, 不改既有表也不回填: 现有演员的 ``overview`` 都是站点原文, 没有记录即「还没翻译过」,
由 ``actor_overview_translate`` 任务按需补译. 降级只丢翻译记录 (已写进 ``overview`` 的译文留在原处, 原文随记录丢失).

Revision ID: a7c31e9d5b02
Revises: c5e8a7d1b3f2
Create Date: 2026-12-09 20:00:00.000000
"""

from collections.abc import Sequence

import sqlalchemy as sa
import sqlmodel
from alembic import op

# revision identifiers, used by Alembic.
revision: str = "a7c31e9d5b02"
down_revision: str | None = "c5e8a7d1b3f2"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "actor_overview_translations",
        sa.Column("actor_id", sa.Integer(), nullable=False),
        sa.Column("status", sa.Enum("OK", "FAILED", "SKIPPED", name="overviewtranslationstatus"), nullable=False),
        sa.Column("source_text", sa.Text(), nullable=False),
        sa.Column("source_site", sqlmodel.sql.sqltypes.AutoString(), nullable=True),
        sa.Column("source_fetched_at", sqlmodel.sql.sqltypes.AutoString(), nullable=True),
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
        sa.PrimaryKeyConstraint("actor_id"),
    )
    op.create_index(
        op.f("ix_actor_overview_translations_status"), "actor_overview_translations", ["status"], unique=False
    )


def downgrade() -> None:
    op.drop_index(op.f("ix_actor_overview_translations_status"), table_name="actor_overview_translations")
    op.drop_table("actor_overview_translations")
