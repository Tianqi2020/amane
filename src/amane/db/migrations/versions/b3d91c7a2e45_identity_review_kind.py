"""identity_reviews.kind: 旧 NFO 审核与片长审核分开存, 唯一键改为 (media_file_id, kind)

Revision ID: b3d91c7a2e45
Revises: 1c9337b0a2c3
Create Date: 2026-12-09 06:10:00.000000
"""

from collections.abc import Sequence

import sqlalchemy as sa
import sqlmodel
from alembic import op

# revision identifiers, used by Alembic.
revision: str = "b3d91c7a2e45"
down_revision: str | None = "1c9337b0a2c3"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def _create(name: str, *, with_kind: bool) -> None:
    columns = [
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("media_file_id", sa.Integer(), nullable=False),
    ]
    if with_kind:
        columns.append(sa.Column("kind", sa.Enum("NFO", "DURATION", name="identityreviewkind"), nullable=False))
    columns += [
        sa.Column("metadata_id", sa.Integer(), nullable=False),
        sa.Column(
            "verdict",
            sa.Enum("NO", "UNDECIDED", "LOW_CONFIDENCE", "UNAVAILABLE", "DURATION", name="identityverdict"),
            nullable=False,
        ),
        sa.Column("confidence", sa.Float(), nullable=True),
        sa.Column("reason", sqlmodel.sql.sqltypes.AutoString(), nullable=False),
        sa.Column("file_duration", sa.Float(), nullable=True),
        sa.Column("difference_reasons", sa.JSON(), nullable=False),
        sa.Column("differences", sa.JSON(), nullable=False),
        sa.Column("status", sa.Enum("PENDING", "RESOLVED", name="identityreviewstatus"), nullable=False),
        sa.Column("resolution", sa.Enum("CONFIRMED", "RECHECKED", name="identityresolution"), nullable=True),
        sa.Column("created_at", sqlmodel.sql.sqltypes.UTCDateTime(), nullable=False),
        sa.Column("updated_at", sqlmodel.sql.sqltypes.UTCDateTime(), nullable=False),
        sa.Column("group_id", sa.Integer(), nullable=True),  # 06c77c47af29 加的任务分组列, 重建时照搬
        sa.ForeignKeyConstraint(["media_file_id"], ["media_files.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(["metadata_id"], ["metadata.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
    ]
    if with_kind:
        columns.append(sa.UniqueConstraint("media_file_id", "kind", name="uq_identity_reviews_media_file_kind"))
    else:
        columns.append(sa.UniqueConstraint("media_file_id"))
    op.create_table(name, *columns)


def _swap(new: str) -> None:
    op.drop_index(op.f("ix_identity_reviews_group_id"), table_name="identity_reviews")
    op.drop_index(op.f("ix_identity_reviews_status"), table_name="identity_reviews")
    op.drop_index(op.f("ix_identity_reviews_metadata_id"), table_name="identity_reviews")
    op.drop_table("identity_reviews")
    op.rename_table(new, "identity_reviews")
    op.create_index(op.f("ix_identity_reviews_metadata_id"), "identity_reviews", ["metadata_id"], unique=False)
    op.create_index(op.f("ix_identity_reviews_status"), "identity_reviews", ["status"], unique=False)
    op.create_index(op.f("ix_identity_reviews_group_id"), "identity_reviews", ["group_id"], unique=False)


_COPY = (
    "id, media_file_id, {kind}metadata_id, verdict, confidence, reason, file_duration, "
    "difference_reasons, differences, status, resolution, created_at, updated_at, group_id"
)


def upgrade() -> None:
    # 表很小: 新建、拷贝、换名 (SQLite 改唯一约束只能重建表). 片长不符 (verdict=DURATION) 的行归到 kind=DURATION.
    _create("identity_reviews_new", with_kind=True)
    op.execute(
        "INSERT INTO identity_reviews_new (" + _COPY.format(kind="kind, ") + ") "
        "SELECT id, media_file_id, CASE WHEN verdict = 'DURATION' THEN 'DURATION' ELSE 'NFO' END, metadata_id, "
        "verdict, confidence, reason, file_duration, difference_reasons, differences, status, resolution, "
        "created_at, updated_at, group_id FROM identity_reviews"
    )
    _swap("identity_reviews_new")


def downgrade() -> None:
    # 回到每个文件一行: 片长审核丢弃 (它们是可再生的派生记录).
    _create("identity_reviews_new", with_kind=False)
    op.execute(
        "INSERT INTO identity_reviews_new (" + _COPY.format(kind="") + ") "
        "SELECT " + _COPY.format(kind="") + " FROM identity_reviews WHERE kind = 'NFO'"
    )
    _swap("identity_reviews_new")
