"""performer flags: movie_performer_flags / actor_performer_flags (变性/伪娘类演员标记的判定结果)

Revision ID: b249b76ba0c9
Revises: b3e8d2a47c15
Create Date: 2026-12-12 21:00:24.603591
"""

from collections.abc import Sequence

import sqlalchemy as sa
import sqlmodel
from alembic import op

# revision identifiers, used by Alembic.
revision: str = "b249b76ba0c9"
down_revision: str | None = "b3e8d2a47c15"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "actor_performer_flags",
        sa.Column("actor_id", sa.Integer(), nullable=False),
        sa.Column("level", sa.String(), nullable=False),
        sa.Column("prompted", sa.Boolean(), nullable=False),
        sa.Column("categories", sa.JSON(), nullable=False),
        sa.Column("category_conflict", sa.Boolean(), nullable=False),
        sa.Column("evidence", sa.JSON(), nullable=False),
        sa.Column("category_bases", sa.JSON(), nullable=False),
        sa.Column("judged_at", sqlmodel.sql.sqltypes.UTCDateTime(), nullable=False),
        sa.Column("code_version", sa.String(), server_default="", nullable=False),
        sa.ForeignKeyConstraint(["actor_id"], ["actors.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("actor_id"),
    )
    op.create_index("ix_actor_performer_flags_level", "actor_performer_flags", ["level", "prompted"], unique=False)
    op.create_table(
        "movie_performer_flags",
        sa.Column("metadata_id", sa.Integer(), nullable=False),
        sa.Column("level", sa.String(), nullable=False),
        sa.Column("prompted", sa.Boolean(), nullable=False),
        sa.Column("categories", sa.JSON(), nullable=False),
        sa.Column("category_conflict", sa.Boolean(), nullable=False),
        sa.Column("evidence", sa.JSON(), nullable=False),
        sa.Column("category_bases", sa.JSON(), nullable=False),
        sa.Column("judged_at", sqlmodel.sql.sqltypes.UTCDateTime(), nullable=False),
        sa.Column("code_version", sa.String(), server_default="", nullable=False),
        sa.ForeignKeyConstraint(["metadata_id"], ["metadata.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("metadata_id"),
    )
    op.create_index("ix_movie_performer_flags_level", "movie_performer_flags", ["level", "prompted"], unique=False)


def downgrade() -> None:
    op.drop_index("ix_movie_performer_flags_level", table_name="movie_performer_flags")
    op.drop_table("movie_performer_flags")
    op.drop_index("ix_actor_performer_flags_level", table_name="actor_performer_flags")
    op.drop_table("actor_performer_flags")
