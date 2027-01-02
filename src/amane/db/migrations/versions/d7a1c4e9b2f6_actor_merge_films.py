"""(fork, Q494) 合并记录改写过哪些片的反查表

``facet_dedup_reviews.affected.changes`` 是 JSON, 「这部片被哪条合并记录改写过」每写一部片都要逐条展开. 建 ``actor_merge_films``
并回填, 之后由触发器随审核行增删改维护. 只新增派生表, 不改任何记录. 以后用批量模式重建 ``facet_dedup_reviews`` 的迁移会丢掉触发器, 须重建.

Revision ID: d7a1c4e9b2f6
Revises: c623b4d8a1f7
Create Date: 2027-01-01 01:50:00
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "d7a1c4e9b2f6"
down_revision: str | None = "c623b4d8a1f7"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_FILL = (
    "INSERT OR IGNORE INTO actor_merge_films (metadata_id, review_id) "
    "SELECT json_extract(value, '$.metadata_id'), {id} FROM {source} "
    "WHERE json_extract(value, '$.metadata_id') IS NOT NULL"
)
_NEW = _FILL.format(id="new.id", source="json_each(new.affected, '$.changes')")
_DROP = "DELETE FROM actor_merge_films WHERE review_id = old.id"


def upgrade() -> None:
    if "actor_merge_films" not in sa.inspect(op.get_bind()).get_table_names():
        op.create_table(
            "actor_merge_films",
            sa.Column("metadata_id", sa.Integer(), nullable=False),
            sa.Column("review_id", sa.Integer(), nullable=False),
            sa.PrimaryKeyConstraint("metadata_id", "review_id"),
        )
        op.create_index("ix_actor_merge_films_review_id", "actor_merge_films", ["review_id"])
    op.execute(
        _FILL.format(
            id="facet_dedup_reviews.id",
            source="facet_dedup_reviews, json_each(facet_dedup_reviews.affected, '$.changes')",
        )
    )
    op.execute(f"CREATE TRIGGER actor_merge_films_insert AFTER INSERT ON facet_dedup_reviews BEGIN {_NEW}; END")
    op.execute(
        f"CREATE TRIGGER actor_merge_films_update AFTER UPDATE OF affected ON facet_dedup_reviews BEGIN {_DROP}; {_NEW}; END"
    )
    op.execute(f"CREATE TRIGGER actor_merge_films_delete AFTER DELETE ON facet_dedup_reviews BEGIN {_DROP}; END")


def downgrade() -> None:
    for name in ("insert", "update", "delete"):
        op.execute(f"DROP TRIGGER actor_merge_films_{name}")
    op.drop_table("actor_merge_films")
