"""compilations: movie_compilations / compilation_links / compilation_edits (合集识别的结果与用户修改)

Revision ID: 4563d6d5f0be
Revises: 639ea17309dd
Create Date: 2026-12-24 20:03:44.208039
"""

from collections.abc import Sequence

import sqlalchemy as sa
import sqlmodel
from alembic import op

# revision identifiers, used by Alembic.
revision: str = "4563d6d5f0be"
down_revision: str | None = "639ea17309dd"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "compilation_edits",
        sa.Column("compilation_key", sqlmodel.sql.sqltypes.AutoString(), nullable=False),
        sa.Column("source_key", sqlmodel.sql.sqltypes.AutoString(), nullable=False),
        sa.Column("compilation_number", sa.String(), nullable=False),
        sa.Column("source_number", sa.String(), nullable=False),
        sa.Column("keep", sa.Boolean(), nullable=False),
        sa.Column("created_at", sqlmodel.sql.sqltypes.UTCDateTime(), nullable=False),
        sa.PrimaryKeyConstraint("compilation_key", "source_key"),
    )
    op.create_table(
        "compilation_links",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("compilation_key", sa.String(), nullable=False),
        sa.Column("compilation_number", sa.String(), nullable=False),
        sa.Column("compilation_id", sa.Integer(), nullable=True),
        sa.Column("compilation_kind", sa.String(), nullable=True),
        sa.Column("source_key", sa.String(), nullable=False),
        sa.Column("source_number", sa.String(), nullable=False),
        sa.Column("source_id", sa.Integer(), nullable=True),
        sa.Column("title", sa.String(), nullable=False),
        sa.Column("position", sa.Integer(), nullable=False),
        sa.Column("level", sa.String(), nullable=False),
        sa.Column("candidate", sa.Boolean(), nullable=False),
        sa.Column("bases", sa.JSON(), nullable=False),
        sa.Column("removed", sa.Boolean(), nullable=False),
        sa.Column("spans", sa.JSON(), nullable=False),
        sa.Column("unheard", sa.Boolean(), nullable=False),
        sa.ForeignKeyConstraint(["compilation_id"], ["metadata.id"], ondelete="SET NULL"),
        sa.ForeignKeyConstraint(["source_id"], ["metadata.id"], ondelete="SET NULL"),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index("ix_compilation_links_compilation_id", "compilation_links", ["compilation_id"], unique=False)
    op.create_index("ix_compilation_links_keys", "compilation_links", ["compilation_key", "source_key"], unique=True)
    op.create_index("ix_compilation_links_source_id", "compilation_links", ["source_id"], unique=False)
    op.create_table(
        "movie_compilations",
        sa.Column("metadata_id", sa.Integer(), nullable=False),
        sa.Column("kind", sa.String(), nullable=False),
        sa.Column("total", sa.Integer(), nullable=False),
        sa.Column("in_library", sa.Integer(), nullable=False),
        sa.Column("level", sa.String(), nullable=True),
        sa.Column("presence", sa.String(), nullable=True),
        sa.Column("judged_at", sqlmodel.sql.sqltypes.UTCDateTime(), nullable=False),
        sa.ForeignKeyConstraint(["metadata_id"], ["metadata.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("metadata_id"),
    )
    op.create_index("ix_movie_compilations_kind", "movie_compilations", ["kind"], unique=False)


def downgrade() -> None:
    op.drop_index("ix_movie_compilations_kind", table_name="movie_compilations")
    op.drop_table("movie_compilations")
    op.drop_index("ix_compilation_links_source_id", table_name="compilation_links")
    op.drop_index("ix_compilation_links_keys", table_name="compilation_links")
    op.drop_index("ix_compilation_links_compilation_id", table_name="compilation_links")
    op.drop_table("compilation_links")
    op.drop_table("compilation_edits")
