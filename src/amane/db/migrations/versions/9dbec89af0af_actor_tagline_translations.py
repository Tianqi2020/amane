"""演员一句话介绍的译文表 (fork)

Revision ID: 9dbec89af0af
Revises: 639ea17309dd
Create Date: 2026-12-24 00:00:00
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "9dbec89af0af"
down_revision: str | None = "639ea17309dd"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "actor_tagline_translations",
        sa.Column("source_hash", sa.String(), nullable=False),
        sa.Column("source_text", sa.Text(), nullable=False),
        sa.Column("status", sa.Enum("OK", "FAILED", "SKIPPED", name="overviewtranslationstatus"), nullable=False),
        sa.Column("translated_text", sa.Text(), nullable=True),
        sa.Column("target_lang", sa.Enum("ZH_CN", "ZH_TW", "JP", "EN", name="language"), nullable=True),
        sa.Column("model", sa.String(), nullable=True),
        sa.Column("error_kind", sa.String(), nullable=True),
        sa.Column("attempts", sa.Integer(), server_default="0", nullable=False),
        sa.Column("updated_at", sa.DateTime(), nullable=False),
        sa.PrimaryKeyConstraint("source_hash"),
    )


def downgrade() -> None:
    op.drop_table("actor_tagline_translations")
