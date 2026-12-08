"""identity_reviews

Revision ID: a9072f74757d
Revises: b550255e252f
Create Date: 2026-12-08 16:59:36.447834
"""

from collections.abc import Sequence

import sqlalchemy as sa
import sqlmodel
from alembic import op

# revision identifiers, used by Alembic.
revision: str = "a9072f74757d"
down_revision: str | None = "b550255e252f"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "identity_reviews",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("media_file_id", sa.Integer(), nullable=False),
        sa.Column("metadata_id", sa.Integer(), nullable=False),
        sa.Column(
            "verdict",
            sa.Enum("NO", "UNDECIDED", "LOW_CONFIDENCE", "UNAVAILABLE", name="identityverdict"),
            nullable=False,
        ),
        sa.Column("confidence", sa.Float(), nullable=True),
        sa.Column("reason", sqlmodel.sql.sqltypes.AutoString(), nullable=False),
        sa.Column("file_duration", sa.Float(), nullable=True),
        sa.Column("difference_reasons", sa.JSON(), nullable=False),
        sa.Column("differences", sa.JSON(), nullable=False),
        sa.Column("status", sa.Enum("PENDING", "RESOLVED", name="identityreviewstatus"), nullable=False),
        sa.Column("resolution", sa.Enum("CONFIRMED", "RECHECKED", name="identityresolution"), nullable=True),
        sa.Column("created_at", sqlmodel.sql.sqltypes.UTCDateTime(), nullable=False),
        sa.Column("updated_at", sqlmodel.sql.sqltypes.UTCDateTime(), nullable=False),
        sa.ForeignKeyConstraint(["media_file_id"], ["media_files.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(["metadata_id"], ["metadata.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("media_file_id"),
    )
    op.create_index(op.f("ix_identity_reviews_metadata_id"), "identity_reviews", ["metadata_id"], unique=False)
    op.create_index(op.f("ix_identity_reviews_status"), "identity_reviews", ["status"], unique=False)


def downgrade() -> None:
    op.drop_index(op.f("ix_identity_reviews_status"), table_name="identity_reviews")
    op.drop_index(op.f("ix_identity_reviews_metadata_id"), table_name="identity_reviews")
    op.drop_table("identity_reviews")
