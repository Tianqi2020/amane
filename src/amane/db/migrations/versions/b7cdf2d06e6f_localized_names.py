"""localized names: (fork) 名称中文版 (演员 / 系列 / 片商 / 厂牌 / 片名), 原名不变

Revision ID: b7cdf2d06e6f
Revises: 4bb83b9c3c2b
Create Date: 2026-12-20 04:41:18.626248
"""

from collections.abc import Sequence

import sqlalchemy as sa
import sqlmodel
from alembic import op

# revision identifiers, used by Alembic.
revision: str = "b7cdf2d06e6f"
down_revision: str | None = "4bb83b9c3c2b"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "localized_names",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("kind", sa.Enum("ACTOR", "SERIES", "STUDIO", "PUBLISHER", "TITLE", name="namekind"), nullable=False),
        sa.Column("source_key", sqlmodel.sql.sqltypes.AutoString(), nullable=False),
        sa.Column("source_text", sqlmodel.sql.sqltypes.AutoString(), nullable=False),
        sa.Column("target", sqlmodel.sql.sqltypes.AutoString(), nullable=False),
        sa.Column("value", sqlmodel.sql.sqltypes.AutoString(), nullable=True),
        sa.Column("origin", sa.Enum("MANUAL", "RECOGNIZED", "RULE", "MACHINE", name="nameorigin"), nullable=False),
        sa.Column("status", sa.Enum("OK", "FAILED", name="localizednamestatus"), nullable=False),
        sa.Column("evidence", sa.JSON(), nullable=True),
        sa.Column("attempts", sa.Integer(), nullable=False),
        sa.Column("updated_at", sqlmodel.sql.sqltypes.UTCDateTime(), nullable=False),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("kind", "source_key", "target", name="uq_localized_names_key"),
    )
    op.create_index(op.f("ix_localized_names_kind"), "localized_names", ["kind"], unique=False)


def downgrade() -> None:
    op.drop_index(op.f("ix_localized_names_kind"), table_name="localized_names")
    op.drop_table("localized_names")
