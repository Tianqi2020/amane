"""rescue_failures: hmv 年龄门失败行重判 (数据步骤, 无结构变化)

hmv 的 ``age_verification`` 失败曾被当成单片的固定失败 (或用完补抓次数), 实测是误判: 商品下架后页面 302 到下架页, 页面被当成年龄空壳页.
判定已改 (下架页 = 该站没有; 真空壳页 = 站点故障), 这里把还没解决的旧行转回暂时失败并清零补抓次数, 由自动补抓重新请求一次:
下架的得到「该站没有」而结案, 其余照新规则走.

降级不还原 (原来的状态与次数没有记下, 且还原只会重现误判).

Revision ID: a2d4c7e19b30
Revises: b7cdf2d06e6f
Create Date: 2026-12-20 18:00:00
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision: str = "a2d4c7e19b30"
down_revision: str | None = "b7cdf2d06e6f"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.execute(
        sa.text(
            "UPDATE rescue_failures SET status = 'failed', retries = 0, last_retry_at = NULL "
            "WHERE site = 'hmv' AND reason = 'age_verification' AND resolved_at IS NULL"
        )
    )


def downgrade() -> None:
    """(fork) 退不回这批行原来的状态与次数; 要原值, 停掉程序用升级前备份换回 (docs/dev/database.md「退回旧版」)."""
