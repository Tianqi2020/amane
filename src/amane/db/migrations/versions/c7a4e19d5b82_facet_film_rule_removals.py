"""facet_film_rule_removals (同步写逐片结论时删掉的兄弟结论, 撤回那次同步时补回).

降级只删这张表 (逐片结论与库里的名字都不动).

Revision ID: c7a4e19d5b82
Revises: b3e8d2a47c15
Create Date: 2026-12-13 10:00:00.000000
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision: str = "c7a4e19d5b82"
down_revision: str | None = "b3e8d2a47c15"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_KIND = sa.Enum("ACTOR", "DIRECTOR", "TAG", "STUDIO", "PUBLISHER", "SERIES", "USER_TAG", name="facetkind")


def upgrade() -> None:
    op.create_table(
        "facet_film_rule_removals",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("kind", _KIND, nullable=False),
        sa.Column("metadata_id", sa.Integer(), nullable=False),
        sa.Column("source_name", sa.String(), nullable=False),
        sa.Column("target_name", sa.String(), nullable=False),
        sa.Column("task_id", sa.Integer(), nullable=True),
        sa.Column("previous_target", sa.String(), nullable=True),
        sa.Column("previous_task_id", sa.Integer(), nullable=True),
        sa.Column("removed_by_task_id", sa.Integer(), nullable=False),
        sa.Column("created_at", sa.DateTime(), nullable=False),
    )
    op.create_index("ix_facet_film_rule_removals_kind", "facet_film_rule_removals", ["kind"])
    op.create_index("ix_facet_film_rule_removals_metadata_id", "facet_film_rule_removals", ["metadata_id"])
    op.create_index(
        "ix_facet_film_rule_removals_removed_by_task_id", "facet_film_rule_removals", ["removed_by_task_id"]
    )


def downgrade() -> None:
    op.drop_table("facet_film_rule_removals")
