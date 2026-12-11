"""learned_genres: 从 JavLibrary 作品页学到的隐藏类别

降级删表: 已学到的类别丢失, 这些名字回到「类别表里没有」的判定 (进大模型 / 待审), 影片标签不动.

Revision ID: d7a3e9b1c4f6
Revises: c0571a2e9b13
Create Date: 2026-12-09 20:00:00.000000
"""

from collections.abc import Sequence

import sqlalchemy as sa
import sqlmodel
from alembic import op

# revision identifiers, used by Alembic.
revision: str = "d7a3e9b1c4f6"
down_revision: str | None = "c0571a2e9b13"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "learned_genres",
        sa.Column("code", sqlmodel.sql.sqltypes.AutoString(), nullable=False),
        sa.Column("name", sqlmodel.sql.sqltypes.AutoString(), nullable=False),
        sa.Column("kind", sqlmodel.sql.sqltypes.AutoString(), nullable=False, server_default="content"),
        sa.Column("source", sqlmodel.sql.sqltypes.AutoString(), nullable=False, server_default="javlibrary"),
        sa.Column("first_number", sqlmodel.sql.sqltypes.AutoString(), nullable=False, server_default=""),
        sa.Column("created_at", sqlmodel.sql.sqltypes.UTCDateTime(), nullable=False),
        sa.PrimaryKeyConstraint("code"),
    )


def downgrade() -> None:
    op.drop_table("learned_genres")
