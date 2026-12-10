"""facet dedup

Revision ID: c5357be46fb2
Revises: f3a91c7d2b46
Create Date: 2026-12-08 20:24:09.316835
"""

from collections.abc import Sequence

import sqlalchemy as sa
import sqlmodel
from alembic import op

from amane.utils.name_key import match_key

# revision identifiers, used by Alembic.
revision: str = "c5357be46fb2"
down_revision: str | None = "f3a91c7d2b46"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_KEYED_TABLES = ("actors", "actor_aliases", "tags", "studios", "publishers", "series")
_BATCH = 5000


def _backfill(table: str) -> None:
    """按当前名字算出比对键写回存量行; 键由 ``match_key`` 在迁移里用 Python 算, 与运行时写入同一口径."""
    bind = op.get_bind()
    rows = bind.execute(sa.text(f"SELECT id, name FROM {table}")).all()
    update = sa.text(f"UPDATE {table} SET match_key = :key WHERE id = :id")
    for start in range(0, len(rows), _BATCH):
        bind.execute(update, [{"id": row_id, "key": match_key(name)} for row_id, name in rows[start : start + _BATCH]])


def upgrade() -> None:
    op.create_table(
        "facet_dedup_reviews",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column(
            "kind",
            sa.Enum("ACTOR", "DIRECTOR", "TAG", "STUDIO", "PUBLISHER", "SERIES", "USER_TAG", name="facetkind"),
            nullable=False,
        ),
        sa.Column("names", sa.JSON(), nullable=False),
        sa.Column("counts", sa.JSON(), nullable=False),
        sa.Column("suggested_canonical", sqlmodel.sql.sqltypes.AutoString(), nullable=True),
        sa.Column("confidence", sa.Float(), nullable=True),
        sa.Column("reason", sqlmodel.sql.sqltypes.AutoString(), nullable=False),
        sa.Column("source", sa.Enum("KEY", "RULE", "LLM", name="facetdedupsource"), nullable=False),
        sa.Column(
            "status",
            sa.Enum("PENDING", "MERGED", "REJECTED", "AUTO_MERGED", "UNDONE", name="facetdedupstatus"),
            nullable=False,
        ),
        sa.Column("decided_canonical", sqlmodel.sql.sqltypes.AutoString(), nullable=True),
        sa.Column("affected", sa.JSON(), nullable=False),
        sa.Column("created_at", sqlmodel.sql.sqltypes.UTCDateTime(), nullable=False),
        sa.Column("decided_at", sqlmodel.sql.sqltypes.UTCDateTime(), nullable=True),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index(op.f("ix_facet_dedup_reviews_kind"), "facet_dedup_reviews", ["kind"], unique=False)
    op.create_index(op.f("ix_facet_dedup_reviews_status"), "facet_dedup_reviews", ["status"], unique=False)
    for table in _KEYED_TABLES:
        op.add_column(
            table, sa.Column("match_key", sqlmodel.sql.sqltypes.AutoString(), server_default="", nullable=False)
        )
        _backfill(table)
        op.create_index(op.f(f"ix_{table}_match_key"), table, ["match_key"], unique=False)


def downgrade() -> None:
    for table in reversed(_KEYED_TABLES):
        op.drop_index(op.f(f"ix_{table}_match_key"), table_name=table)
        op.drop_column(table, "match_key")
    op.drop_index(op.f("ix_facet_dedup_reviews_status"), table_name="facet_dedup_reviews")
    op.drop_index(op.f("ix_facet_dedup_reviews_kind"), table_name="facet_dedup_reviews")
    op.drop_table("facet_dedup_reviews")
