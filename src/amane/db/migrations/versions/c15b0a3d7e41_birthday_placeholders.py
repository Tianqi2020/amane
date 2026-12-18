"""birthday placeholders: 各站生日占位写法的统计缓存

Revision ID: c15b0a3d7e41
Revises: a7d3e91b5c24
Create Date: 2026-12-18 22:10:00.000000
"""

from collections.abc import Sequence

import sqlalchemy as sa
import sqlmodel
from alembic import op

# revision identifiers, used by Alembic.
revision: str = "c15b0a3d7e41"
down_revision: str | None = "a7d3e91b5c24"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "birthday_placeholders",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("site", sa.String(), nullable=False),
        sa.Column("kind", sa.String(), nullable=False),
        sa.Column("value", sa.String(), nullable=False),
        sa.Column("count", sa.Integer(), nullable=False),
        sa.Column("sample", sa.Integer(), nullable=False),
        sa.Column("expected", sa.Float(), server_default="0", nullable=False),
        sa.Column("computed_at", sqlmodel.sql.sqltypes.UTCDateTime(), nullable=False),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index("ix_birthday_placeholders_site", "birthday_placeholders", ["site", "kind", "value"], unique=True)


def downgrade() -> None:
    op.drop_index("ix_birthday_placeholders_site", table_name="birthday_placeholders")
    op.drop_table("birthday_placeholders")
