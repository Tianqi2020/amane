"""index finished scrape tasks by number (fork)

``list_site_ok_numbers`` (补抓任务开跑前、批量提交判重) 原先每次扫全部刮削任务行. 只给已完成的刮削任务按番号建部分索引.

downgrade: 删掉该索引.

Revision ID: b7e2f4a19c83
Revises: a5e0c7b93d14
Create Date: 2026-12-30 00:00:00.000000
"""

from collections.abc import Sequence

from alembic import op

# revision identifiers, used by Alembic.
revision: str = "b7e2f4a19c83"
down_revision: str | None = "a5e0c7b93d14"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_INDEX = "ix_tasks_scrape_done_number"


def upgrade() -> None:
    op.execute(
        f"CREATE INDEX IF NOT EXISTS {_INDEX} ON tasks (upper(json_extract(payload, '$.number')), finished_at) "
        "WHERE type = 'SCRAPE' AND status = 'DONE'"
    )


def downgrade() -> None:
    op.execute(f"DROP INDEX IF EXISTS {_INDEX}")
