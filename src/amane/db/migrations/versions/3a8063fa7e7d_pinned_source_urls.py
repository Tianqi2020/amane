"""(fork) pinned source urls: 用户给影片指定的来源详情页网址

Revision ID: 3a8063fa7e7d
Revises: c4b12e7a9d35
Create Date: 2026-12-18 17:01:01.905877
"""

from collections.abc import Sequence

import sqlalchemy as sa
import sqlmodel
from alembic import op

# revision identifiers, used by Alembic.
revision: str = "3a8063fa7e7d"
down_revision: str | None = "c4b12e7a9d35"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """只建新表, 不动旧数据."""
    op.create_table(
        "pinned_source_urls",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("metadata_id", sa.Integer(), nullable=False),
        sa.Column("site", sqlmodel.sql.sqltypes.AutoString(), nullable=False),
        sa.Column("url", sqlmodel.sql.sqltypes.AutoString(), nullable=False),
        sa.Column("created_at", sqlmodel.sql.sqltypes.UTCDateTime(), nullable=False),
        sa.Column("updated_at", sqlmodel.sql.sqltypes.UTCDateTime(), nullable=False),
        sa.ForeignKeyConstraint(["metadata_id"], ["metadata.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("metadata_id", "site", name="uq_pinned_source_urls_metadata_site"),
    )
    op.create_index(op.f("ix_pinned_source_urls_metadata_id"), "pinned_source_urls", ["metadata_id"], unique=False)


def downgrade() -> None:
    op.drop_index(op.f("ix_pinned_source_urls_metadata_id"), table_name="pinned_source_urls")
    op.drop_table("pinned_source_urls")
