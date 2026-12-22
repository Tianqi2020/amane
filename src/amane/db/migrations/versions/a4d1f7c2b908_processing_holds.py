"""processing_holds: (fork) 「暂停处理」标记与清单状态

Revision ID: a4d1f7c2b908
Revises: e7b3a1c9d524
Create Date: 2026-12-22 12:00:00.000000
"""

from collections.abc import Sequence

import sqlalchemy as sa
import sqlmodel
from alembic import op

# revision identifiers, used by Alembic.
revision: str = "a4d1f7c2b908"
down_revision: str | None = "e7b3a1c9d524"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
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


def downgrade() -> None:
    op.drop_table("processing_hold_state")
    op.drop_index("ux_processing_holds_active_key", table_name="processing_holds")
    op.drop_table("processing_holds")
