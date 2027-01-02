"""unmask_records original_hash backfill

Revision ID: 7192fb1c478c
Revises: a3a27748cb40
Create Date: 2026-12-09 21:21:30.759674
"""

import hashlib
from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision: str = "7192fb1c478c"
down_revision: str | None = "a3a27748cb40"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    # 上一步加列前写的行没有原文哈希: 按 original 补 (sha256 前 16 位, 同 db/repos/unmask.py).
    conn = op.get_bind()
    rows = conn.execute(sa.text("SELECT id, original FROM unmask_records WHERE original_hash = ''")).all()
    for row_id, original in rows:
        conn.execute(
            sa.text("UPDATE unmask_records SET original_hash = :hash WHERE id = :id"),
            {"hash": hashlib.sha256(original.encode("utf-8")).hexdigest()[:16], "id": row_id},
        )


def downgrade() -> None:
    """(fork) 回退不清哈希 (上一步回退时整列随之删掉); 要原值, 停掉程序用升级前备份换回 (docs/dev/database.md「退回旧版」)."""
    pass
