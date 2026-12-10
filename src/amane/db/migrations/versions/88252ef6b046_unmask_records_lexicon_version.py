"""unmask_records lexicon_version

Revision ID: 88252ef6b046
Revises: e80dc03965c1
Create Date: 2026-12-09 20:25:42.376843
"""

from collections.abc import Sequence

import sqlalchemy as sa
import sqlmodel
from alembic import op

# revision identifiers, used by Alembic.
revision: str = "88252ef6b046"
down_revision: str | None = "e80dc03965c1"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    # autogenerate 还报了 facet_dedup_reviews / schedules / tasks 的枚举列与 metadata 两个表达式索引, 是 SQLite 反射的误报, 已删.
    op.add_column(
        "unmask_records",
        sa.Column("lexicon_version", sqlmodel.sql.sqltypes.AutoString(), server_default="", nullable=False),
    )


def downgrade() -> None:
    op.drop_column("unmask_records", "lexicon_version")
