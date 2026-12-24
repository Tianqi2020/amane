"""(fork) transcode jobs: 视频转码的排队与开关 (``db/transcode_models.py``)

Revision ID: 639ea17309dd
Revises: 0388348ba1fe
Create Date: 2026-12-24 17:15:25.186268
"""

from collections.abc import Sequence

import sqlalchemy as sa
import sqlmodel
from alembic import op

# revision identifiers, used by Alembic.
revision: str = "639ea17309dd"
down_revision: str | None = "0388348ba1fe"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "transcode_jobs",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("origin", sa.String(), nullable=False),
        sa.Column("status", sa.String(), nullable=False),
        sa.Column("step", sa.String(), nullable=False),
        sa.Column("number", sqlmodel.sql.sqltypes.AutoString(), nullable=True),
        sa.Column("variant", sqlmodel.sql.sqltypes.AutoString(), nullable=False),
        sa.Column("match_key", sqlmodel.sql.sqltypes.AutoString(), nullable=False),
        sa.Column("cd", sa.Integer(), nullable=True),
        sa.Column("source", sqlmodel.sql.sqltypes.AutoString(), nullable=False),
        sa.Column("source_size", sa.BigInteger(), nullable=False),
        sa.Column("source_mtime_ns", sa.BigInteger(), nullable=False),
        sa.Column("source_sha1", sqlmodel.sql.sqltypes.AutoString(), nullable=True),
        sa.Column("version", sqlmodel.sql.sqltypes.AutoString(), nullable=True),
        sa.Column("original_id", sa.Integer(), nullable=True),
        sa.Column("urgent", sa.Integer(), nullable=False),
        sa.Column("plan", sa.JSON(), nullable=False),
        sa.Column("problem", sa.String(), nullable=True),
        sa.Column("detail", sqlmodel.sql.sqltypes.AutoString(), nullable=True),
        sa.Column("wait_until", sqlmodel.sql.sqltypes.UTCDateTime(), nullable=True),
        sa.Column("output", sqlmodel.sql.sqltypes.AutoString(), nullable=True),
        sa.Column("output_size", sa.BigInteger(), nullable=True),
        sa.Column("output_sha1", sqlmodel.sql.sqltypes.AutoString(), nullable=True),
        sa.Column("verdict", sa.String(), nullable=True),
        sa.Column("media_file_id", sa.Integer(), nullable=True),
        sa.Column("replaced_at", sqlmodel.sql.sqltypes.UTCDateTime(), nullable=True),
        sa.Column("uploaded_at", sqlmodel.sql.sqltypes.UTCDateTime(), nullable=True),
        sa.Column("created_at", sqlmodel.sql.sqltypes.UTCDateTime(), nullable=False),
        sa.Column("updated_at", sqlmodel.sql.sqltypes.UTCDateTime(), nullable=False),
        sa.Column("finished_at", sqlmodel.sql.sqltypes.UTCDateTime(), nullable=True),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index(op.f("ix_transcode_jobs_match_key"), "transcode_jobs", ["match_key"], unique=False)
    op.create_index(op.f("ix_transcode_jobs_output_sha1"), "transcode_jobs", ["output_sha1"], unique=False)
    op.create_index(op.f("ix_transcode_jobs_source"), "transcode_jobs", ["source"], unique=False)
    op.create_index(op.f("ix_transcode_jobs_source_sha1"), "transcode_jobs", ["source_sha1"], unique=False)
    op.create_index(op.f("ix_transcode_jobs_status"), "transcode_jobs", ["status"], unique=False)
    op.create_table(
        "transcode_state",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("paused", sa.Boolean(), nullable=False),
        sa.Column("stopped", sqlmodel.sql.sqltypes.AutoString(), nullable=True),
        sa.Column("error", sqlmodel.sql.sqltypes.AutoString(), nullable=True),
        sa.Column("updated_at", sqlmodel.sql.sqltypes.UTCDateTime(), nullable=False),
        sa.PrimaryKeyConstraint("id"),
    )


def downgrade() -> None:
    op.drop_table("transcode_state")
    op.drop_index(op.f("ix_transcode_jobs_status"), table_name="transcode_jobs")
    op.drop_index(op.f("ix_transcode_jobs_source_sha1"), table_name="transcode_jobs")
    op.drop_index(op.f("ix_transcode_jobs_source"), table_name="transcode_jobs")
    op.drop_index(op.f("ix_transcode_jobs_output_sha1"), table_name="transcode_jobs")
    op.drop_index(op.f("ix_transcode_jobs_match_key"), table_name="transcode_jobs")
    op.drop_table("transcode_jobs")
