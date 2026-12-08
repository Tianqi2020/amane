"""metadata_release_kinds

Revision ID: c8a631dd9286
Revises: a9072f74757d
Create Date: 2026-12-08 17:35:04.551142
"""

from collections.abc import Sequence

import sqlalchemy as sa
import sqlmodel
from alembic import op

# revision identifiers, used by Alembic.
revision: str = "c8a631dd9286"
down_revision: str | None = "a9072f74757d"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column("metadata", sa.Column("release_physical", sqlmodel.sql.sqltypes.AutoString(), nullable=True))
    op.add_column("metadata", sa.Column("release_digital", sqlmodel.sql.sqltypes.AutoString(), nullable=True))


def downgrade() -> None:
    op.drop_column("metadata", "release_digital")
    op.drop_column("metadata", "release_physical")
