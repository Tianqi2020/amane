"""unmask decisions: 打码还原的人工判定 (第二层), 只追加, 改判时旧行补 superseded_at / superseded_by.

Revision ID: 666eb4005246
Revises: d7a41c9e5b28
Create Date: 2026-12-11 16:27:14.814876
"""

from collections.abc import Sequence

import sqlalchemy as sa
import sqlmodel
from alembic import op

# revision identifiers, used by Alembic.
revision: str = "666eb4005246"
down_revision: str | None = "d7a41c9e5b28"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "unmask_decisions",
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
        sa.Column("original_sha256", sqlmodel.sql.sqltypes.AutoString(), nullable=False),
        sa.Column("source", sqlmodel.sql.sqltypes.AutoString(), nullable=True),
        sa.Column("source_payload_sha256", sqlmodel.sql.sqltypes.AutoString(), nullable=True),
        sa.Column("start", sa.Integer(), nullable=False),
        sa.Column("masked", sqlmodel.sql.sqltypes.AutoString(), nullable=False),
        sa.Column(
            "action", sa.Enum("FILL", "KEEP_MASKED", "SKIP_CATEGORY", name="unmaskdecisionaction"), nullable=False
        ),
        sa.Column("fill", sqlmodel.sql.sqltypes.AutoString(), nullable=True),
        sa.Column("decided_by", sqlmodel.sql.sqltypes.AutoString(), nullable=False),
        sa.Column("note", sqlmodel.sql.sqltypes.AutoString(), nullable=True),
        sa.Column("code_version", sqlmodel.sql.sqltypes.AutoString(), nullable=False),
        sa.Column("created_at", sqlmodel.sql.sqltypes.UTCDateTime(), nullable=False),
        sa.Column("superseded_at", sqlmodel.sql.sqltypes.UTCDateTime(), nullable=True),
        sa.Column("superseded_by", sa.Integer(), nullable=True),
        sa.ForeignKeyConstraint(["metadata_id"], ["metadata.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index(op.f("ix_unmask_decisions_metadata_id"), "unmask_decisions", ["metadata_id"], unique=False)
    op.create_index(op.f("ix_unmask_decisions_superseded_at"), "unmask_decisions", ["superseded_at"], unique=False)
    op.create_index(
        "uq_unmask_decisions_current",
        "unmask_decisions",
        ["metadata_id", "field", "original_sha256", "start", "masked"],
        unique=True,
        sqlite_where=sa.text("superseded_at IS NULL"),
    )


def downgrade() -> None:
    op.drop_index(
        "uq_unmask_decisions_current", table_name="unmask_decisions", sqlite_where=sa.text("superseded_at IS NULL")
    )
    op.drop_index(op.f("ix_unmask_decisions_superseded_at"), table_name="unmask_decisions")
    op.drop_index(op.f("ix_unmask_decisions_metadata_id"), table_name="unmask_decisions")
    op.drop_table("unmask_decisions")
