"""forum links: decoded Baidu QR share link

Revision ID: c3a81f5d2e94
Revises: 76959a3891ff
Create Date: 2026-12-17 22:00:00.000000
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision: str = "c3a81f5d2e94"
down_revision: str | None = "76959a3891ff"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """只加列 (全可空), 不动旧数据: 存量 ``baidu_qr`` 行的 ``decode_status`` 为空, 由读取链接清单时补解码."""
    with op.batch_alter_table("forum_links") as batch_op:
        batch_op.add_column(sa.Column("decode_status", sa.String(), nullable=True))
        batch_op.add_column(sa.Column("decoded_url", sa.String(), nullable=True))
        batch_op.add_column(sa.Column("decoded_code", sa.String(), nullable=True))


def downgrade() -> None:
    with op.batch_alter_table("forum_links") as batch_op:
        batch_op.drop_column("decoded_code")
        batch_op.drop_column("decoded_url")
        batch_op.drop_column("decode_status")
