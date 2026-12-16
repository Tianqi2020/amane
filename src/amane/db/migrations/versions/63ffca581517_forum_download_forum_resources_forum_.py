"""forum download: forum_resources / forum_links / forum_tracking

Revision ID: 63ffca581517
Revises: e51ce5a981f8
Create Date: 2026-12-16 02:46:49.373578
"""

from collections.abc import Sequence

import sqlalchemy as sa
import sqlmodel
from alembic import op

# revision identifiers, used by Alembic.
revision: str = "63ffca581517"
down_revision: str | None = "e51ce5a981f8"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "forum_links",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("number", sqlmodel.sql.sqltypes.AutoString(), nullable=False),
        sa.Column("resource_id", sqlmodel.sql.sqltypes.AutoString(), nullable=False),
        sa.Column("source", sqlmodel.sql.sqltypes.AutoString(), nullable=False),
        sa.Column("value", sqlmodel.sql.sqltypes.AutoString(), nullable=False),
        sa.Column("extract_code", sqlmodel.sql.sqltypes.AutoString(), nullable=True),
        sa.Column("unzip_password", sqlmodel.sql.sqltypes.AutoString(), nullable=True),
        sa.Column("created_at", sqlmodel.sql.sqltypes.UTCDateTime(), nullable=False),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("resource_id", "source", "value", name="uq_forum_links_resource_source_value"),
    )
    op.create_index(op.f("ix_forum_links_number"), "forum_links", ["number"], unique=False)
    op.create_index(op.f("ix_forum_links_resource_id"), "forum_links", ["resource_id"], unique=False)
    op.create_table(
        "forum_resources",
        sa.Column("resource_id", sqlmodel.sql.sqltypes.AutoString(), nullable=False),
        sa.Column("number", sqlmodel.sql.sqltypes.AutoString(), nullable=False),
        sa.Column("board_id", sqlmodel.sql.sqltypes.AutoString(), nullable=True),
        sa.Column("board_name", sqlmodel.sql.sqltypes.AutoString(), nullable=True),
        sa.Column("title", sqlmodel.sql.sqltypes.AutoString(), nullable=False),
        sa.Column("found_at", sqlmodel.sql.sqltypes.UTCDateTime(), nullable=False),
        sa.Column("downloaded_at", sqlmodel.sql.sqltypes.UTCDateTime(), nullable=True),
        sa.Column("download_file", sqlmodel.sql.sqltypes.AutoString(), nullable=True),
        sa.Column("last_error", sqlmodel.sql.sqltypes.AutoString(), nullable=True),
        sa.PrimaryKeyConstraint("resource_id"),
    )
    op.create_index(op.f("ix_forum_resources_number"), "forum_resources", ["number"], unique=False)
    op.create_table(
        "forum_tracking",
        sa.Column("number", sqlmodel.sql.sqltypes.AutoString(), nullable=False),
        sa.Column("origin", sqlmodel.sql.sqltypes.AutoString(), nullable=False),
        sa.Column("release_date", sa.Date(), nullable=True),
        sa.Column("added_at", sqlmodel.sql.sqltypes.UTCDateTime(), nullable=False),
        sa.Column("next_search_at", sqlmodel.sql.sqltypes.UTCDateTime(), nullable=True),
        sa.Column("last_searched_at", sqlmodel.sql.sqltypes.UTCDateTime(), nullable=True),
        sa.Column("stop_after", sqlmodel.sql.sqltypes.UTCDateTime(), nullable=True),
        sa.Column("found", sa.Boolean(), server_default=sa.text("0"), nullable=False),
        sa.Column("last_result", sqlmodel.sql.sqltypes.AutoString(), nullable=True),
        sa.PrimaryKeyConstraint("number"),
    )


def downgrade() -> None:
    op.drop_table("forum_tracking")
    op.drop_index(op.f("ix_forum_resources_number"), table_name="forum_resources")
    op.drop_table("forum_resources")
    op.drop_index(op.f("ix_forum_links_resource_id"), table_name="forum_links")
    op.drop_index(op.f("ix_forum_links_number"), table_name="forum_links")
    op.drop_table("forum_links")
