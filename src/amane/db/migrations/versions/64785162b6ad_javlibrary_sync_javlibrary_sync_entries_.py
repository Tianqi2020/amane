"""javlibrary sync: javlibrary_sync_entries / javlibrary_wanted (JavLibrary 状态同步的账本与想要清单)

Revision ID: 64785162b6ad
Revises: a5e18c3d7b92
Create Date: 2026-12-13 23:42:28.734032
"""

from collections.abc import Sequence

import sqlalchemy as sa
import sqlmodel
from alembic import op

# revision identifiers, used by Alembic.
revision: str = "64785162b6ad"
down_revision: str | None = "a5e18c3d7b92"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "javlibrary_sync_entries",
        sa.Column("number", sqlmodel.sql.sqltypes.AutoString(), nullable=False),
        sa.Column("video_code", sqlmodel.sql.sqltypes.AutoString(), nullable=True),
        sa.Column("ajax_id", sqlmodel.sql.sqltypes.AutoString(), nullable=True),
        sa.Column("page_number", sqlmodel.sql.sqltypes.AutoString(), nullable=True),
        sa.Column("owned", sa.Boolean(), nullable=True),
        sa.Column("watched", sa.Boolean(), nullable=True),
        sa.Column("synced_at", sqlmodel.sql.sqltypes.UTCDateTime(), nullable=True),
        sa.Column("last_error", sqlmodel.sql.sqltypes.AutoString(), nullable=True),
        sa.Column("delete_confirmed", sa.Boolean(), server_default=sa.false(), nullable=False),
        sa.Column("updated_at", sqlmodel.sql.sqltypes.UTCDateTime(), nullable=False),
        sa.PrimaryKeyConstraint("number"),
    )
    op.create_table(
        "javlibrary_wanted",
        sa.Column("number", sqlmodel.sql.sqltypes.AutoString(), nullable=False),
        sa.Column("video_code", sqlmodel.sql.sqltypes.AutoString(), nullable=False),
        sa.Column("first_seen_at", sqlmodel.sql.sqltypes.UTCDateTime(), nullable=False),
        sa.Column("last_seen_at", sqlmodel.sql.sqltypes.UTCDateTime(), nullable=False),
        sa.PrimaryKeyConstraint("number"),
    )


def downgrade() -> None:
    op.drop_table("javlibrary_wanted")
    op.drop_table("javlibrary_sync_entries")
