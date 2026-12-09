"""metadata_discard

Revision ID: ce11ed57f4a7
Revises: 2fabef524a77
Create Date: 2026-12-08 18:39:25.564673
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision: str = "ce11ed57f4a7"
down_revision: str | None = "2fabef524a77"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column("metadata", sa.Column("discarded_at", sa.DateTime(), nullable=True))
    op.add_column("metadata", sa.Column("discard", sa.JSON(), nullable=True))
    op.create_index(op.f("ix_metadata_discarded_at"), "metadata", ["discarded_at"], unique=False)


def downgrade() -> None:
    op.drop_index(op.f("ix_metadata_discarded_at"), table_name="metadata")
    op.drop_column("metadata", "discard")
    op.drop_column("metadata", "discarded_at")
