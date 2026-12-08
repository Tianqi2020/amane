"""metadata rating

Revision ID: aaeaf5996ffa
Revises: c8a631dd9286
Create Date: 2026-12-08 18:29:58.553845
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision: str = "aaeaf5996ffa"
down_revision: str | None = "c8a631dd9286"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column("metadata", sa.Column("rating", sa.Float(), nullable=True))
    # 回填旧口径 (scores 首值); 综合评分由运行期按当前配置重算.
    op.execute(
        sa.text(
            "UPDATE metadata SET rating = (SELECT value FROM json_each(metadata.scores) LIMIT 1) "
            "WHERE json_valid(scores) AND json_type(scores) = 'object'"
        )
    )


def downgrade() -> None:
    op.drop_column("metadata", "rating")
