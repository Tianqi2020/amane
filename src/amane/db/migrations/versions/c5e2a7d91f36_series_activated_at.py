"""series.activated_at: (fork) 系列门槛, 本库 >= 2 部时激活, 只升不降

Revision ID: c5e2a7d91f36
Revises: 4a864285e72b
Create Date: 2026-12-21 21:00:00.000000
"""

from collections.abc import Sequence

import sqlalchemy as sa
import sqlmodel
from alembic import op

# revision identifiers, used by Alembic.
revision: str = "c5e2a7d91f36"
down_revision: str | None = "4a864285e72b"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    with op.batch_alter_table("series") as batch_op:
        batch_op.add_column(sa.Column("activated_at", sqlmodel.sql.sqltypes.UTCDateTime(), nullable=True))


def downgrade() -> None:
    with op.batch_alter_table("series") as batch_op:
        batch_op.drop_column("activated_at")
