"""unmask records: 打码 (和谐) 字词还原的依据与待审项, 每部每字段一行.

Revision ID: e80dc03965c1
Revises: c5e8a7d1b3f2
Create Date: 2026-12-09 19:18:43.603459
"""

from collections.abc import Sequence

import sqlalchemy as sa
import sqlmodel
from alembic import op

# revision identifiers, used by Alembic.
revision: str = "e80dc03965c1"
down_revision: str | None = "c5e8a7d1b3f2"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "unmask_records",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("metadata_id", sa.Integer(), nullable=False),
        sa.Column(
            "field",
            sa.Enum(
                "TITLE",
                "PLOT",
                "ACTORS",
                "DIRECTORS",
                "TAGS",
                "SERIES",
                "RELEASE",
                "RUNTIME",
                "PUBLISHER",
                "STUDIO",
                "POSTER_URLS",
                "THUMB_URLS",
                "TRAILER_URLS",
                "EXTRAFANART",
                "SCORE",
                name="metadatafield",
            ),
            nullable=False,
        ),
        sa.Column("original", sqlmodel.sql.sqltypes.AutoString(), nullable=False),
        sa.Column("restored", sqlmodel.sql.sqltypes.AutoString(), nullable=False),
        sa.Column("spans", sa.JSON(), nullable=False),
        sa.Column("pending", sa.Integer(), nullable=False),
        sa.Column("updated_at", sqlmodel.sql.sqltypes.UTCDateTime(), nullable=False),
        sa.ForeignKeyConstraint(["metadata_id"], ["metadata.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("metadata_id", "field", name="uq_unmask_records_metadata_field"),
    )
    op.create_index(op.f("ix_unmask_records_metadata_id"), "unmask_records", ["metadata_id"], unique=False)
    op.create_index(op.f("ix_unmask_records_pending"), "unmask_records", ["pending"], unique=False)


def downgrade() -> None:
    op.drop_index(op.f("ix_unmask_records_pending"), table_name="unmask_records")
    op.drop_index(op.f("ix_unmask_records_metadata_id"), table_name="unmask_records")
    op.drop_table("unmask_records")
