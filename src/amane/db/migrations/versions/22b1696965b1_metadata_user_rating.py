"""metadata user rating

Revision ID: 22b1696965b1
Revises: aaeaf5996ffa
Create Date: 2026-12-08 19:37:42.295089
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision: str = "22b1696965b1"
down_revision: str | None = "aaeaf5996ffa"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    # autogenerate 同时产出的索引与枚举差异是比较器对表达式索引 / 枚举列的误报, 已删除.
    op.add_column("metadata", sa.Column("user_rating", sa.Float(), nullable=True))


def downgrade() -> None:
    op.drop_column("metadata", "user_rating")
