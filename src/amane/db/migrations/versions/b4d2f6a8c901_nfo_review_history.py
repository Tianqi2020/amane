"""(fork) nfo field reviews keep superseded rows

Revision ID: b4d2f6a8c901
Revises: a3f1c7d9e524
Create Date: 2026-12-24 18:00:00
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "b4d2f6a8c901"
down_revision: str | None = "a3f1c7d9e524"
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
