"""facet_rule_changes (同步每次写自动规则的前后值)、facet_name_reverts (撤回过某次同步的「撤销过」标记) 与 facet_film_rules (逐片改名的结论, 重刮时套用).

撤回一次「同步片商 / 厂牌名」要把那次新增 / 修改 / 删除的自动规则恢复原状, 规则的前值要有地方找; 撤回之后同步要跳过涉及的牌子, 标记放数据库里.
降级只删这三张表 (规则与库里的名字都不动).

Revision ID: b3e8d2a47c15
Revises: cdcad1ca2a6f
Create Date: 2026-12-12 20:00:00.000000
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision: str = "b3e8d2a47c15"
down_revision: str | None = "cdcad1ca2a6f"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_KIND = sa.Enum("ACTOR", "DIRECTOR", "TAG", "STUDIO", "PUBLISHER", "SERIES", "USER_TAG", name="facetkind")


def upgrade() -> None:
    op.create_table(
        "facet_rule_changes",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("task_id", sa.Integer(), nullable=True),
        sa.Column("kind", _KIND, nullable=False),
        sa.Column("source_name", sa.String(), nullable=False),
        sa.Column("change", sa.String(), nullable=False),
        sa.Column("before_target", sa.String(), nullable=True),
        sa.Column("before_evidence", sa.JSON(), nullable=True),
        sa.Column("after_target", sa.String(), nullable=True),
        sa.Column("after_evidence", sa.JSON(), nullable=True),
        sa.Column("created_at", sa.DateTime(), nullable=False),
    )
    op.create_index("ix_facet_rule_changes_task_id", "facet_rule_changes", ["task_id"])
    op.create_index("ix_facet_rule_changes_kind", "facet_rule_changes", ["kind"])
    op.create_table(
        "facet_name_reverts",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("kind", _KIND, nullable=False),
        sa.Column("task_id", sa.Integer(), nullable=True),
        sa.Column("name_keys", sa.JSON(), nullable=False),
        sa.Column("names_sample", sa.JSON(), nullable=False),
        sa.Column("created_at", sa.DateTime(), nullable=False),
    )
    op.create_index("ix_facet_name_reverts_kind", "facet_name_reverts", ["kind"])
    op.create_index("ix_facet_name_reverts_task_id", "facet_name_reverts", ["task_id"])
    op.create_table(
        "facet_film_rules",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("kind", _KIND, nullable=False),
        sa.Column("metadata_id", sa.Integer(), nullable=False),
        sa.Column("source_name", sa.String(), nullable=False),
        sa.Column("target_name", sa.String(), nullable=False),
        sa.Column("task_id", sa.Integer(), nullable=True),
        sa.Column("previous_target", sa.String(), nullable=True),
        sa.Column("previous_task_id", sa.Integer(), nullable=True),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.UniqueConstraint("kind", "metadata_id", "source_name", name="uq_facet_film_rules_key"),
    )
    op.create_index("ix_facet_film_rules_kind", "facet_film_rules", ["kind"])
    op.create_index("ix_facet_film_rules_metadata_id", "facet_film_rules", ["metadata_id"])
    op.create_index("ix_facet_film_rules_task_id", "facet_film_rules", ["task_id"])


def downgrade() -> None:
    op.drop_table("facet_film_rules")
    op.drop_table("facet_name_reverts")
    op.drop_table("facet_rule_changes")
