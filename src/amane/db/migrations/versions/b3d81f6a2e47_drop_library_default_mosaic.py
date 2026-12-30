"""drop library default mosaic

Revision ID: b3d81f6a2e47
Revises: 7c2e9b4d1a35
Create Date: 2026-12-08 18:00:00.000000
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision: str = "b3d81f6a2e47"
down_revision: str | None = "7c2e9b4d1a35"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

# 写迁移时 ``MosaicNature`` 的成员名快照, 不引用应用代码.
_MOSAIC_NATURES = ("CENSORED", "UNCENSORED", "CRACKED", "LEAKED")


def upgrade() -> None:
    """版本改按 NFO 判断, 不再有本库版本."""
    with op.batch_alter_table("libraries") as batch_op:
        batch_op.drop_column("default_mosaic")


def downgrade() -> None:
    with op.batch_alter_table("libraries") as batch_op:
        batch_op.add_column(sa.Column("default_mosaic", sa.Enum(*_MOSAIC_NATURES, name="mosaicnature"), nullable=True))
