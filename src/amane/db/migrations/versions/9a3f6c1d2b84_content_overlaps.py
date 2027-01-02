"""(fork) content_overlaps / movie_forms: 内容已在库的标记与影片形态; series_catalog_works.llm_answer

Revision ID: 9a3f6c1d2b84
Revises: d7a1c4e9b2f6
Create Date: 2026-12-31 00:00:02

只建两张新表、给清单作品加一个可空列 (合集结论盖掉的大模型原答案), 不改任何已有值.
"""

from collections.abc import Sequence

import sqlalchemy as sa
import sqlmodel
from alembic import op

revision: str = "9a3f6c1d2b84"
down_revision: str | None = "d7a1c4e9b2f6"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "content_overlaps",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("metadata_id", sa.Integer(), nullable=False),
        sa.Column("other_id", sa.Integer(), nullable=False),
        sa.Column("other_number", sa.String(), nullable=False),
        sa.Column("presence", sa.String(), nullable=False),
        sa.Column("relation", sa.String(), nullable=False),
        sa.Column("basis", sa.String(), nullable=False),
        sa.Column("unmatched_seconds", sa.Float(), nullable=True),
        sa.Column("longest_gap_seconds", sa.Float(), nullable=True),
        sa.Column("covered_ratio", sa.Float(), nullable=True),
        sa.Column("judged_at", sqlmodel.sql.sqltypes.UTCDateTime(), nullable=False),
        sa.ForeignKeyConstraint(["metadata_id"], ["metadata.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(["other_id"], ["metadata.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("metadata_id", "other_id", name="uq_content_overlaps_pair"),
    )
    op.create_index("ix_content_overlaps_metadata_id", "content_overlaps", ["metadata_id"])
    op.create_index("ix_content_overlaps_other_id", "content_overlaps", ["other_id"])
    op.create_index("ix_content_overlaps_presence", "content_overlaps", ["presence"])
    op.create_table(
        "movie_forms",
        sa.Column("metadata_id", sa.Integer(), nullable=False),
        sa.Column("form", sa.String(), nullable=False),
        sa.Column("file_seconds", sa.Float(), nullable=True),
        sa.Column("judged_at", sqlmodel.sql.sqltypes.UTCDateTime(), nullable=False),
        sa.ForeignKeyConstraint(["metadata_id"], ["metadata.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("metadata_id"),
    )
    op.add_column("series_catalog_works", sa.Column("llm_answer", sa.JSON(), nullable=True))


def downgrade() -> None:
    with op.batch_alter_table("series_catalog_works") as batch:
        batch.drop_column("llm_answer")
    op.drop_table("movie_forms")
    op.drop_index("ix_content_overlaps_presence", table_name="content_overlaps")
    op.drop_index("ix_content_overlaps_other_id", table_name="content_overlaps")
    op.drop_index("ix_content_overlaps_metadata_id", table_name="content_overlaps")
    op.drop_table("content_overlaps")
