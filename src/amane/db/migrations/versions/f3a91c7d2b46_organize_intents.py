"""organize_intents

Revision ID: f3a91c7d2b46
Revises: 22b1696965b1
Create Date: 2026-12-08 23:30:00.000000
"""

from collections.abc import Sequence

import sqlalchemy as sa
import sqlmodel
from alembic import op

# revision identifiers, used by Alembic.
revision: str = "f3a91c7d2b46"
down_revision: str | None = "22b1696965b1"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "organize_intents",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("media_file_id", sa.Integer(), nullable=False),
        sa.Column("source_path", sqlmodel.sql.sqltypes.AutoString(), nullable=False),
        sa.Column("dest_path", sqlmodel.sql.sqltypes.AutoString(), nullable=False),
        sa.Column("library_root", sqlmodel.sql.sqltypes.AutoString(), nullable=False),
        sa.Column("dest_library_id", sa.Integer(), nullable=True),
        sa.Column("move_mode", sqlmodel.sql.sqltypes.AutoString(), nullable=True),
        sa.Column("created_at", sqlmodel.sql.sqltypes.UTCDateTime(), nullable=False),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("media_file_id"),
    )


def downgrade() -> None:
    op.drop_table("organize_intents")
