"""costar records: 名单不空时漏掉的共演的补入 / 待审记录 (第二层), 每部每人一行.

Revision ID: c0571a2e9b13
Revises: d0a4b621e0f5
Create Date: 2026-12-10 02:40:00.000000
"""

from collections.abc import Sequence

import sqlalchemy as sa
import sqlmodel
from alembic import op

# revision identifiers, used by Alembic.
revision: str = "c0571a2e9b13"
down_revision: str | None = "d0a4b621e0f5"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "costar_records",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("metadata_id", sa.Integer(), nullable=False),
        sa.Column("name", sqlmodel.sql.sqltypes.AutoString(), nullable=False),
        sa.Column(
            "status", sa.Enum("ADOPTED", "SOURCE_GONE", "PENDING", "REVOKED", name="costarstatus"), nullable=False
        ),
        sa.Column("reason", sqlmodel.sql.sqltypes.AutoString(), nullable=True),
        sa.Column("sources", sa.JSON(), nullable=False),
        sa.Column("groups", sa.JSON(), nullable=False),
        sa.Column("written", sa.JSON(), nullable=False),
        sa.Column("code_version", sqlmodel.sql.sqltypes.AutoString(), server_default="", nullable=False),
        sa.Column("created_at", sqlmodel.sql.sqltypes.UTCDateTime(), nullable=False),
        sa.Column("updated_at", sqlmodel.sql.sqltypes.UTCDateTime(), nullable=False),
        sa.ForeignKeyConstraint(["metadata_id"], ["metadata.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("metadata_id", "name", name="uq_costar_records_metadata_name"),
    )
    op.create_index(op.f("ix_costar_records_metadata_id"), "costar_records", ["metadata_id"], unique=False)
    op.create_index(op.f("ix_costar_records_status"), "costar_records", ["status"], unique=False)


def downgrade() -> None:
    op.drop_index(op.f("ix_costar_records_status"), table_name="costar_records")
    op.drop_index(op.f("ix_costar_records_metadata_id"), table_name="costar_records")
    op.drop_table("costar_records")
