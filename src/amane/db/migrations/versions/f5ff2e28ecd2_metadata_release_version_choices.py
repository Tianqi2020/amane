"""metadata release version choices

(fork) 影片版本的手动选择 (``db/release_version_models.py``); 自动识别的版本不落库.

Revision ID: f5ff2e28ecd2
Revises: c4b12e7a9d35
Create Date: 2026-12-18 19:03:51.713594
"""

from collections.abc import Sequence

import sqlalchemy as sa
import sqlmodel
from alembic import op

# revision identifiers, used by Alembic.
revision: str = "f5ff2e28ecd2"
down_revision: str | None = "c4b12e7a9d35"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "metadata_release_versions",
        sa.Column("metadata_id", sa.Integer(), nullable=False),
        sa.Column("name", sqlmodel.sql.sqltypes.AutoString(), nullable=False),
        sa.Column("chosen_at", sqlmodel.sql.sqltypes.UTCDateTime(), nullable=False),
        sa.ForeignKeyConstraint(["metadata_id"], ["metadata.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("metadata_id"),
    )


def downgrade() -> None:
    op.drop_table("metadata_release_versions")
