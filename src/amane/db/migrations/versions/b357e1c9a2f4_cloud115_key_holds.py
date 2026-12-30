"""(fork) 钥匙没导出而留着的旧文件, 与用户确认删除的记录

Revision ID: b357e1c9a2f4
Revises: a5e0c7b93d14
Create Date: 2026-12-30 00:00:00

只加一张表, 不改任何旧行.
"""

from collections.abc import Sequence

import sqlalchemy as sa
import sqlmodel
from alembic import op

# revision identifiers, used by Alembic.
revision: str = "b357e1c9a2f4"
down_revision: str | None = "a5e0c7b93d14"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "cloud115_key_holds",
        sa.Column("file_id", sqlmodel.sql.sqltypes.AutoString(), nullable=False),
        sa.Column("key_id", sqlmodel.sql.sqltypes.AutoString(), nullable=False),
        sa.Column("pack_id", sqlmodel.sql.sqltypes.AutoString(), nullable=False),
        sa.Column("original_id", sa.Integer(), nullable=True),
        sa.Column("number", sqlmodel.sql.sqltypes.AutoString(), nullable=True),
        sa.Column("name", sqlmodel.sql.sqltypes.AutoString(), nullable=False),
        sa.Column("path", sqlmodel.sql.sqltypes.AutoString(), nullable=False),
        sa.Column("size", sa.Integer(), nullable=False),
        sa.Column("sha1", sqlmodel.sql.sqltypes.AutoString(), nullable=True),
        sa.Column("held_at", sqlmodel.sql.sqltypes.UTCDateTime(), nullable=False),
        sa.Column("confirmed_at", sqlmodel.sql.sqltypes.UTCDateTime(), nullable=True),
        sa.Column("confirmed_by", sqlmodel.sql.sqltypes.AutoString(), nullable=True),
        sa.Column("statement", sqlmodel.sql.sqltypes.AutoString(), nullable=True),
        sa.PrimaryKeyConstraint("file_id", "key_id"),
    )
    op.create_index(op.f("ix_cloud115_key_holds_original_id"), "cloud115_key_holds", ["original_id"], unique=False)


def downgrade() -> None:
    op.drop_index(op.f("ix_cloud115_key_holds_original_id"), table_name="cloud115_key_holds")
    op.drop_table("cloud115_key_holds")
