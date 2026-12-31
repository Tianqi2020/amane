"""演员站点重试次数重新计 (数据步骤, 无结构变化)

``actor_site_retries.retries`` 里混有出口全在冷却、一个请求也没发出的重试 (现由 ``handlers/actor_first_fetch.py::refund_unsent`` 退回),
表里分不出哪几次真的请求过, 所以一律从 0 重新数: 代价是这些 (演员, 站) 最多再各请求 3 次. 上次排的时刻不动. 降级不还原次数.

Revision ID: bc86ae35b9d2
Revises: 2af7dbe95511
Create Date: 2026-12-23 02:19:44.638732
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision: str = "bc86ae35b9d2"
down_revision: str | None = "2af7dbe95511"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.get_bind().execute(sa.text("UPDATE actor_site_retries SET retries = 0 WHERE retries > 0"))


def downgrade() -> None:
    """(fork) 退不回原来的次数; 要原值, 停掉程序用升级前备份换回 (docs/dev/database.md「退回旧版」)."""
