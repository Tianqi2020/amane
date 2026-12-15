"""actor_trusted_sites: 用户认定的可信来源站 (不可信来源回撤的豁免)

Revision ID: 204d26ba9547
Revises: 0b434758ad59
Create Date: 2026-12-15 16:25:13.607759
"""

from collections.abc import Sequence

import sqlalchemy as sa
import sqlmodel
from alembic import op

# revision identifiers, used by Alembic.
revision: str = "204d26ba9547"
down_revision: str | None = "0b434758ad59"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "actor_trusted_sites",
        sa.Column("actor_id", sa.Integer(), nullable=False),
        sa.Column("site", sqlmodel.sql.sqltypes.AutoString(), nullable=False),
        sa.Column("trusted_at", sqlmodel.sql.sqltypes.UTCDateTime(), nullable=False),
        sa.Column("note", sqlmodel.sql.sqltypes.AutoString(), nullable=False),
        sa.ForeignKeyConstraint(["actor_id"], ["actors.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("actor_id", "site"),
    )


def downgrade() -> None:
    op.drop_table("actor_trusted_sites")
