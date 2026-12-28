"""(fork) 共演记录带判定依据

Revision ID: a5e0c7b93d14
Revises: b7c3a91f5d20
Create Date: 2026-12-27 00:00:00

只加一列, 不改任何旧行 (旧行的 ``basis`` 留空).
"""

from collections.abc import Sequence

import sqlalchemy as sa
import sqlmodel
from alembic import op

# revision identifiers, used by Alembic.
revision: str = "a5e0c7b93d14"
down_revision: str | None = "b7c3a91f5d20"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column("costar_records", sa.Column("basis", sqlmodel.sql.sqltypes.AutoString(), nullable=True))


def downgrade() -> None:
    # SQLite 支持直接 DROP COLUMN; batch 重建表会丢掉表达式索引与部分索引.
    op.drop_column("costar_records", "basis")
