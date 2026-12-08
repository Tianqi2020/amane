"""duplicate_reviews

Revision ID: 4a1f3e0620cb
Revises: 5930a8db922e
Create Date: 2026-12-08 12:12:38.633934
"""

from collections.abc import Sequence

import sqlalchemy as sa
import sqlmodel
from alembic import op

# revision identifiers, used by Alembic.
revision: str = "4a1f3e0620cb"
down_revision: str | None = "5930a8db922e"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "duplicate_reviews",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("media_file_id", sa.Integer(), nullable=True),
        sa.Column("other_media_file_id", sa.Integer(), nullable=True),
        sa.Column("metadata_id", sa.Integer(), nullable=False),
        sa.Column("path", sqlmodel.sql.sqltypes.AutoString(), nullable=False),
        sa.Column("other_path", sqlmodel.sql.sqltypes.AutoString(), nullable=False),
        sa.Column("status", sa.Enum("PENDING", "RESOLVED", name="duplicatereviewstatus"), nullable=False),
        sa.Column(
            "resolution",
            sa.Enum("REPLACE", "KEEP_OLD", "KEEP_BOTH", "SOURCE_CHANGED", name="duplicateresolution"),
            nullable=True,
        ),
        sa.Column("approved_other_ids", sa.JSON(), nullable=True),
        sa.Column("created_at", sqlmodel.sql.sqltypes.UTCDateTime(), nullable=False),
        sa.Column("updated_at", sqlmodel.sql.sqltypes.UTCDateTime(), nullable=False),
        sa.ForeignKeyConstraint(["media_file_id"], ["media_files.id"], ondelete="SET NULL"),
        sa.ForeignKeyConstraint(["metadata_id"], ["metadata.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(["other_media_file_id"], ["media_files.id"], ondelete="SET NULL"),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("media_file_id"),
    )
    op.create_index(op.f("ix_duplicate_reviews_metadata_id"), "duplicate_reviews", ["metadata_id"], unique=False)
    op.create_index(op.f("ix_duplicate_reviews_status"), "duplicate_reviews", ["status"], unique=False)


def downgrade() -> None:
    op.drop_index(op.f("ix_duplicate_reviews_status"), table_name="duplicate_reviews")
    op.drop_index(op.f("ix_duplicate_reviews_metadata_id"), table_name="duplicate_reviews")
    op.drop_table("duplicate_reviews")
