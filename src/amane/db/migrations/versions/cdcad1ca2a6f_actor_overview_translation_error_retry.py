"""actor_overview_translations.error_retry: 失败前重问所用的策略

只加一列可空字符串, 不回填 (旧记录没有重问策略, 为空). 降级删除该列.

Revision ID: cdcad1ca2a6f
Revises: 5d2b8f4a6c19
Create Date: 2026-12-12 18:05:40.400614
"""

from collections.abc import Sequence

import sqlalchemy as sa
import sqlmodel
from alembic import op

# revision identifiers, used by Alembic.
revision: str = "cdcad1ca2a6f"
down_revision: str | None = "5d2b8f4a6c19"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    with op.batch_alter_table("actor_overview_translations") as batch:
        batch.add_column(sa.Column("error_retry", sqlmodel.sql.sqltypes.AutoString(), nullable=True))


def downgrade() -> None:
    with op.batch_alter_table("actor_overview_translations") as batch:
        batch.drop_column("error_retry")
