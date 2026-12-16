"""actors.data_exhausted_at: 各站已查、来源没有资料的演员记下判定时间

Revision ID: b8c41f6e2a90
Revises: a7d3e91c4b58
Create Date: 2026-12-16 15:00:00.000000
"""

from collections.abc import Sequence

import sqlalchemy as sa
import sqlmodel
from alembic import op

# revision identifiers, used by Alembic.
revision: str = "b8c41f6e2a90"
down_revision: str | None = "a7d3e91c4b58"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    with op.batch_alter_table("actors") as batch_op:
        batch_op.add_column(sa.Column("data_exhausted_at", sqlmodel.sql.sqltypes.UTCDateTime(), nullable=True))


def downgrade() -> None:
    with op.batch_alter_table("actors") as batch_op:
        batch_op.drop_column("data_exhausted_at")
