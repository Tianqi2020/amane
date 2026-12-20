"""download requests: (fork) 加入下载的请求表

Revision ID: c16d0a1b2e3f
Revises: b7cdf2d06e6f
Create Date: 2026-12-20 12:00:00.000000
"""

from collections.abc import Sequence

import sqlalchemy as sa
import sqlmodel
from alembic import op

# revision identifiers, used by Alembic.
revision: str = "c16d0a1b2e3f"
down_revision: str | None = "b7cdf2d06e6f"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "download_requests",
        sa.Column("number", sqlmodel.sql.sqltypes.AutoString(), nullable=False),
        sa.Column("kind", sqlmodel.sql.sqltypes.AutoString(), nullable=False),
        sa.Column("status", sqlmodel.sql.sqltypes.AutoString(), nullable=False),
        sa.Column("search_mode", sqlmodel.sql.sqltypes.AutoString(), nullable=False),
        sa.Column("metadata_id", sa.Integer(), nullable=True),
        sa.Column("source", sqlmodel.sql.sqltypes.AutoString(), nullable=False),
        sa.Column("prev_origin", sqlmodel.sql.sqltypes.AutoString(), nullable=True),
        sa.Column("jl_state", sqlmodel.sql.sqltypes.AutoString(), nullable=False),
        sa.Column("jl_video_code", sqlmodel.sql.sqltypes.AutoString(), nullable=True),
        sa.Column("jl_error", sqlmodel.sql.sqltypes.AutoString(), nullable=True),
        sa.Column("jl_attempts", sa.Integer(), nullable=False),
        sa.Column("jl_next_at", sqlmodel.sql.sqltypes.UTCDateTime(), nullable=True),
        sa.Column("created_at", sqlmodel.sql.sqltypes.UTCDateTime(), nullable=False),
        sa.Column("updated_at", sqlmodel.sql.sqltypes.UTCDateTime(), nullable=False),
        sa.Column("canceled_at", sqlmodel.sql.sqltypes.UTCDateTime(), nullable=True),
        sa.Column("done_at", sqlmodel.sql.sqltypes.UTCDateTime(), nullable=True),
        sa.Column("discard_archives", sa.JSON(), nullable=True),
        sa.PrimaryKeyConstraint("number"),
    )
    op.create_index(op.f("ix_download_requests_status"), "download_requests", ["status"], unique=False)
    op.create_index("ix_download_requests_jl", "download_requests", ["jl_state", "jl_next_at"], unique=False)


def downgrade() -> None:
    op.drop_index("ix_download_requests_jl", table_name="download_requests")
    op.drop_index(op.f("ix_download_requests_status"), table_name="download_requests")
    op.drop_table("download_requests")
