"""source_gaps: 「暂时找不到 (无源)」的派生记录 (fork)

Revision ID: a1f6c2d9e4b8
Revises: c41a7d9e2b58
Create Date: 2026-12-27 00:00:00

只加表, 不动任何旧行.
"""

from collections.abc import Sequence

import sqlalchemy as sa
import sqlmodel
from alembic import op

# revision identifiers, used by Alembic.
revision: str = "a1f6c2d9e4b8"
down_revision: str | None = "c41a7d9e2b58"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "source_gaps",
        sa.Column("metadata_id", sa.Integer(), nullable=False),
        sa.Column("item", sqlmodel.sql.sqltypes.AutoString(), nullable=False),
        sa.Column("state", sqlmodel.sql.sqltypes.AutoString(), nullable=False),
        sa.Column("kind", sqlmodel.sql.sqltypes.AutoString(), nullable=True),
        sa.Column("considered", sa.JSON(), nullable=False),
        sa.Column("classified_at", sqlmodel.sql.sqltypes.UTCDateTime(), nullable=False),
        sa.Column("auto_retries", sa.Integer(), nullable=False),
        sa.Column("failed_retries", sa.Integer(), nullable=False),
        sa.Column("last_retry_at", sqlmodel.sql.sqltypes.UTCDateTime(), nullable=True),
        sa.Column("last_retry_cause", sqlmodel.sql.sqltypes.AutoString(), nullable=True),
        sa.Column("resolved_at", sqlmodel.sql.sqltypes.UTCDateTime(), nullable=True),
        sa.Column("resolved_by", sqlmodel.sql.sqltypes.AutoString(), nullable=True),
        sa.ForeignKeyConstraint(["metadata_id"], ["metadata.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("metadata_id", "item"),
    )


def downgrade() -> None:
    op.drop_table("source_gaps")
