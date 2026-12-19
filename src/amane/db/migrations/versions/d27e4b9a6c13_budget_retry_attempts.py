"""budget retry attempts: 预算 / 过盾补抓按番号的尝试记录

Revision ID: d27e4b9a6c13
Revises: c15b0a3d7e41
Create Date: 2026-12-19 10:00:00.000000
"""

from collections.abc import Sequence

import sqlalchemy as sa
import sqlmodel
from alembic import op

# revision identifiers, used by Alembic.
revision: str = "d27e4b9a6c13"
down_revision: str | None = "c15b0a3d7e41"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "budget_retry_attempts",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("site", sa.String(), nullable=False),
        sa.Column("number", sa.String(), nullable=False),
        sa.Column("attempts", sa.Integer(), server_default="0", nullable=False),
        sa.Column("last_at", sqlmodel.sql.sqltypes.UTCDateTime(), nullable=False),
        sa.Column("next_at", sqlmodel.sql.sqltypes.UTCDateTime(), nullable=False),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index("ix_budget_retry_attempts_key", "budget_retry_attempts", ["site", "number"], unique=True)


def downgrade() -> None:
    op.drop_index("ix_budget_retry_attempts_key", table_name="budget_retry_attempts")
    op.drop_table("budget_retry_attempts")
