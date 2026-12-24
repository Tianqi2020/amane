"""(fork) nfo field reviews keep superseded rows

Revision ID: 9513c4de76a3
Revises: 6af5b1599f9d
Create Date: 2026-12-24 18:00:00
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "9513c4de76a3"
down_revision: str | None = "6af5b1599f9d"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_OLD = sa.Enum("PENDING", "LLM", "MANUAL", name="nforeviewstatus")
_NEW = sa.Enum("PENDING", "LLM", "MANUAL", "SUPERSEDED", name="nforeviewstatus")


def upgrade() -> None:
    with op.batch_alter_table("nfo_field_reviews") as batch:
        batch.drop_constraint("uq_nfo_field_reviews_metadata_field", type_="unique")
        batch.alter_column("status", existing_type=_OLD, type_=_NEW, existing_nullable=False)
    op.create_index(
        "uq_nfo_field_reviews_current",
        "nfo_field_reviews",
        ["metadata_id", "field"],
        unique=True,
        sqlite_where=sa.text("status != 'SUPERSEDED'"),
    )


def downgrade() -> None:
    op.drop_index("uq_nfo_field_reviews_current", table_name="nfo_field_reviews")
    op.execute("DELETE FROM nfo_field_reviews WHERE status = 'SUPERSEDED'")
    with op.batch_alter_table("nfo_field_reviews") as batch:
        batch.alter_column("status", existing_type=_NEW, type_=_OLD, existing_nullable=False)
        batch.create_unique_constraint("uq_nfo_field_reviews_metadata_field", ["metadata_id", "field"])
