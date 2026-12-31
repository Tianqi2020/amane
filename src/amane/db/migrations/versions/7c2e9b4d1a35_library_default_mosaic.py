"""library default mosaic

Revision ID: 7c2e9b4d1a35
Revises: 4a1f3e0620cb
Create Date: 2026-12-08 15:30:00.000000
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision: str = "7c2e9b4d1a35"
down_revision: str | None = "4a1f3e0620cb"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

# 写迁移时 ``MosaicNature`` 的成员名快照, 不引用应用代码.
_MOSAIC_NATURES = ("CENSORED", "UNCENSORED", "CRACKED", "LEAKED")


def upgrade() -> None:
    """本库版本; 空为自动识别."""
    with op.batch_alter_table("libraries") as batch_op:
        batch_op.add_column(sa.Column("default_mosaic", sa.Enum(*_MOSAIC_NATURES, name="mosaicnature"), nullable=True))


def downgrade() -> None:
    with op.batch_alter_table("libraries") as batch_op:
        batch_op.drop_column("default_mosaic")
