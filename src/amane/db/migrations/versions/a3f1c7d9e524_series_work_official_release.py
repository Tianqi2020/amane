"""(fork) series catalog works: official release date

Revision ID: a3f1c7d9e524
Revises: 0388348ba1fe
Create Date: 2026-12-24 12:00:00
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "a3f1c7d9e524"
down_revision: str | None = "0388348ba1fe"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    with op.batch_alter_table("series_catalog_works") as batch:
        batch.add_column(sa.Column("official_release", sa.String(), nullable=True))
    with op.batch_alter_table("series_catalog_links") as batch:
        batch.add_column(sa.Column("foreign_basis", sa.String(), nullable=True))


def downgrade() -> None:
    with op.batch_alter_table("series_catalog_links") as batch:
        batch.drop_column("foreign_basis")
    with op.batch_alter_table("series_catalog_works") as batch:
        batch.drop_column("official_release")
