"""library organize targets

Revision ID: b550255e252f
Revises: b3d81f6a2e47
Create Date: 2026-12-08 14:22:37.828812
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision: str = "b550255e252f"
down_revision: str | None = "b3d81f6a2e47"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    with op.batch_alter_table("libraries") as batch_op:
        batch_op.add_column(sa.Column("series_kind", sa.String(), nullable=False, server_default="NONE"))
        batch_op.add_column(sa.Column("organize_target_id", sa.Integer(), nullable=True))
        batch_op.add_column(sa.Column("misfit_target_id", sa.Integer(), nullable=True))


def downgrade() -> None:
    with op.batch_alter_table("libraries") as batch_op:
        batch_op.drop_column("misfit_target_id")
        batch_op.drop_column("organize_target_id")
        batch_op.drop_column("series_kind")
