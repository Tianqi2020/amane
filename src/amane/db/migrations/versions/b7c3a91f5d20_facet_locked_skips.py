"""facet_locked_skips: 被用户锁挡下的统一写法改动 (fork)

Revision ID: b7c3a91f5d20
Revises: a1f6c2d9e4b8
Create Date: 2026-12-28 00:00:00

只加表, 不动任何旧行.
"""

from collections.abc import Sequence

import sqlalchemy as sa
import sqlmodel
from alembic import op

# revision identifiers, used by Alembic.
revision: str = "b7c3a91f5d20"
down_revision: str | None = "a1f6c2d9e4b8"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_KIND = sa.Enum("ACTOR", "DIRECTOR", "TAG", "STUDIO", "PUBLISHER", "SERIES", "USER_TAG", name="facetkind")


def upgrade() -> None:
    op.create_table(
        "facet_locked_skips",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("metadata_id", sa.Integer(), nullable=False),
        sa.Column("kind", _KIND, nullable=False),
        sa.Column("removed", sa.JSON(), nullable=False),
        sa.Column("added", sa.JSON(), nullable=False),
        sa.Column("source", sqlmodel.sql.sqltypes.AutoString(), nullable=False),
        sa.Column("writes_nfo", sa.Boolean(), nullable=False),
        sa.Column("created_at", sa.DateTime(), nullable=False),
    )
    op.create_index("ix_facet_locked_skips_metadata_id", "facet_locked_skips", ["metadata_id"])


def downgrade() -> None:
    op.drop_table("facet_locked_skips")
