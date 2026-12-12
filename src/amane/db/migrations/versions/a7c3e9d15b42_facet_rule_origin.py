"""facet_rules 加来路与依据: ``origin`` (manual / r18dev, 旧行迁成 manual) 与 ``evidence`` (JSON, 可空).

「同步片商 / 厂牌名」按 r18dev 的牌子写 alias, 要和人手建的规则分开: 自动规则可整批重算, 手动规则一律不动.

Revision ID: a7c3e9d15b42
Revises: e1f4a9c7b3d2
Create Date: 2026-12-12 10:00:00.000000
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision: str = "a7c3e9d15b42"
down_revision: str | None = "e1f4a9c7b3d2"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    with op.batch_alter_table("facet_rules") as batch_op:
        batch_op.add_column(
            sa.Column(
                "origin",
                sa.Enum("MANUAL", "R18DEV", name="facetruleorigin"),
                nullable=False,
                server_default="MANUAL",
            )
        )
        batch_op.add_column(sa.Column("evidence", sa.JSON(), nullable=True))


def downgrade() -> None:
    # 自动规则是可重算的派生数据, 回退时连同依据一起丢掉; 手动规则保留.
    op.execute(sa.text("DELETE FROM facet_rules WHERE origin = 'R18DEV'"))
    with op.batch_alter_table("facet_rules") as batch_op:
        batch_op.drop_column("evidence")
        batch_op.drop_column("origin")
