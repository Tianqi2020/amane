"""(fork) drop processing_holds

Revision ID: c3e8d51f0a27
Revises: 277e6c1b5c9d
Create Date: 2026-12-27 00:00:00.000000

- 「暂停处理」(按番号加标记、让各流程跳过) 是没经用户同意加的, 用户要求整个去掉; 代码已删, 这里删掉它的两张表.
- 删表即删数据 (用户同意); 旧备份里仍有. downgrade 只建回空表结构.
- 115 任务、转码任务里因暂停在等的行 (``problem = 'held'``, 枚举值已删) 去掉这个原因, 到 ``wait_until`` 照常再做.
- 115 重新打包、115 任务、转码因「暂停清单读不出」自己停下的 (``stopped = 'holds_unknown'``, 枚举值已删) 改成用户停的 (空), 照旧停着等用户再开.
"""

from collections.abc import Sequence

import sqlalchemy as sa
import sqlmodel
from alembic import op

# revision identifiers, used by Alembic.
revision: str = "c3e8d51f0a27"
down_revision: str | None = "277e6c1b5c9d"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.execute(sa.text("DROP INDEX IF EXISTS ux_processing_holds_active_key"))
    op.execute(sa.text("DROP TABLE IF EXISTS processing_holds"))
    op.execute(sa.text("DROP TABLE IF EXISTS processing_hold_state"))
    for table in ("cloud115_jobs", "transcode_jobs"):
        op.execute(sa.text(f"UPDATE {table} SET problem = NULL, detail = NULL WHERE problem = 'held'"))
    for table in ("cloud115_repack_state", "cloud115_job_state", "transcode_state"):
        op.execute(sa.text(f"UPDATE {table} SET stopped = NULL WHERE stopped = 'holds_unknown'"))


def downgrade() -> None:
    text = sqlmodel.sql.sqltypes.AutoString
    when = sqlmodel.sql.sqltypes.UTCDateTime
    op.create_table(
        "processing_holds",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("number", text(), nullable=False),
        sa.Column("key", text(), nullable=False),
        sa.Column("reason", text(), nullable=False),
        sa.Column("note", text(), nullable=True),
        sa.Column("created_at", when(), nullable=False),
        sa.Column("released_at", when(), nullable=True),
        sa.Column("release_basis", text(), nullable=True),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index(
        "ux_processing_holds_active_key",
        "processing_holds",
        ["key"],
        unique=True,
        sqlite_where=sa.text("released_at IS NULL"),
    )
    op.create_table(
        "processing_hold_state",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("initialized_at", when(), nullable=True),
        sa.Column("import_error", text(), nullable=True),
        sa.PrimaryKeyConstraint("id"),
    )
