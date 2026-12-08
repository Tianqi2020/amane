"""series catalogs

Revision ID: 2fabef524a77
Revises: aaeaf5996ffa
Create Date: 2026-12-08 18:30:53.515078
"""

from collections.abc import Sequence

import sqlalchemy as sa
import sqlmodel
from alembic import op

# revision identifiers, used by Alembic.
revision: str = "2fabef524a77"
down_revision: str | None = "aaeaf5996ffa"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "series_catalogs",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("dmm_series_id", sqlmodel.sql.sqltypes.AutoString(), nullable=False),
        sa.Column("name", sqlmodel.sql.sqltypes.AutoString(), nullable=False),
        sa.Column("refreshed_at", sqlmodel.sql.sqltypes.UTCDateTime(), nullable=True),
        sa.Column("refresh_error", sqlmodel.sql.sqltypes.AutoString(), nullable=True),
        sa.Column("initialized", sa.Boolean(), nullable=False),
        sa.Column("created_at", sqlmodel.sql.sqltypes.UTCDateTime(), nullable=False),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("dmm_series_id"),
    )
    op.create_table(
        "series_catalog_links",
        sa.Column("series_id", sa.Integer(), nullable=False),
        sa.Column("catalog_id", sa.Integer(), nullable=True),
        sa.Column("error", sqlmodel.sql.sqltypes.AutoString(), nullable=True),
        sa.Column("checked_at", sqlmodel.sql.sqltypes.UTCDateTime(), nullable=False),
        sa.ForeignKeyConstraint(["catalog_id"], ["series_catalogs.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(["series_id"], ["series.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("series_id"),
    )
    op.create_index(op.f("ix_series_catalog_links_catalog_id"), "series_catalog_links", ["catalog_id"], unique=False)
    op.create_table(
        "series_catalog_works",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("catalog_id", sa.Integer(), nullable=False),
        sa.Column("number", sqlmodel.sql.sqltypes.AutoString(), nullable=False),
        sa.Column("content_id", sqlmodel.sql.sqltypes.AutoString(), nullable=True),
        sa.Column("title", sqlmodel.sql.sqltypes.AutoString(), nullable=True),
        sa.Column("release", sqlmodel.sql.sqltypes.AutoString(), nullable=True),
        sa.Column("cover_url", sqlmodel.sql.sqltypes.AutoString(), nullable=True),
        sa.Column("actors", sa.JSON(), nullable=True),
        sa.Column("first_seen_at", sqlmodel.sql.sqltypes.UTCDateTime(), nullable=False),
        sa.Column("is_new", sa.Boolean(), nullable=False),
        sa.Column("in_source", sa.Boolean(), nullable=False),
        sa.ForeignKeyConstraint(["catalog_id"], ["series_catalogs.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("catalog_id", "number", name="uq_series_catalog_works_number"),
    )
    op.create_index(op.f("ix_series_catalog_works_catalog_id"), "series_catalog_works", ["catalog_id"], unique=False)
    op.create_index(op.f("ix_series_catalog_works_number"), "series_catalog_works", ["number"], unique=False)


def downgrade() -> None:
    op.drop_index(op.f("ix_series_catalog_works_number"), table_name="series_catalog_works")
    op.drop_index(op.f("ix_series_catalog_works_catalog_id"), table_name="series_catalog_works")
    op.drop_table("series_catalog_works")
    op.drop_index(op.f("ix_series_catalog_links_catalog_id"), table_name="series_catalog_links")
    op.drop_table("series_catalog_links")
    op.drop_table("series_catalogs")
