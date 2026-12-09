"""series catalog subscribed_at

Revision ID: a7d3c91e5b20
Revises: 4898f6ec5482
Create Date: 2026-12-09 10:00:00.000000
"""

from collections.abc import Sequence

import sqlalchemy as sa
import sqlmodel
from alembic import op

# revision identifiers, used by Alembic.
revision: str = "a7d3c91e5b20"
down_revision: str | None = "4898f6ec5482"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    with op.batch_alter_table("series_catalogs", schema=None) as batch_op:
        batch_op.add_column(sa.Column("subscribed_at", sqlmodel.sql.sqltypes.UTCDateTime(), nullable=True))


def downgrade() -> None:
    with op.batch_alter_table("series_catalogs", schema=None) as batch_op:
        batch_op.drop_column("subscribed_at")
