"""organize_intents.phase: 路径已补提交但附属文件 (NFO / 链接 / 图片 / 字幕) 待补的状态

降级会丢掉 ``sidecars_pending`` 标记: 记录回到普通的挪动意图, 旧版对账见库记录已指向目标就当已提交清掉,
这些片的 NFO / 链接 / 图片不会再被自动补写 (去向库根工作文件里「整理被打断」那一行仍在).

Revision ID: c5e8a7d1b3f2
Revises: 83975f40718f
Create Date: 2026-12-09 18:00:00.000000
"""

from collections.abc import Sequence

import sqlalchemy as sa
import sqlmodel
from alembic import op

# revision identifiers, used by Alembic.
revision: str = "c5e8a7d1b3f2"
down_revision: str | None = "83975f40718f"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    with op.batch_alter_table("organize_intents") as batch:
        batch.add_column(sa.Column("phase", sqlmodel.sql.sqltypes.AutoString(), nullable=False, server_default="move"))


def downgrade() -> None:
    with op.batch_alter_table("organize_intents") as batch:
        batch.drop_column("phase")
