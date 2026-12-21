"""download requests: (fork) JavLibrary 写入意图 (加 / 撤), 中断恢复用

Revision ID: d3b8f1a6c9e2
Revises: c16d0a1b2e3f
Create Date: 2026-12-20 18:00:00.000000
"""

from collections.abc import Sequence

import sqlalchemy as sa
import sqlmodel
from alembic import op

# revision identifiers, used by Alembic.
revision: str = "d3b8f1a6c9e2"
down_revision: str | None = "c16d0a1b2e3f"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    with op.batch_alter_table("download_requests") as batch:
        batch.add_column(sa.Column("jl_intent", sqlmodel.sql.sqltypes.AutoString(), nullable=True))


def downgrade() -> None:
    with op.batch_alter_table("download_requests") as batch:
        batch.drop_column("jl_intent")
