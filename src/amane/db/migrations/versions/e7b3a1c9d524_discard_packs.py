"""discard_packs: (fork) 弃置压缩包登记 (在哪、用哪把钥匙), 不随弃置片数据删除

Revision ID: e7b3a1c9d524
Revises: c5e2a7d91f36
Create Date: 2026-12-21 23:30:00.000000
"""

from collections.abc import Sequence

import sqlalchemy as sa
import sqlmodel
from alembic import op

# revision identifiers, used by Alembic.
revision: str = "e7b3a1c9d524"
down_revision: str | None = "c5e2a7d91f36"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    text = sqlmodel.sql.sqltypes.AutoString
    op.create_table(
        "discard_packs",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("number", text(), nullable=False),
        sa.Column("variant", text(), nullable=False),
        sa.Column("kind", text(), nullable=False),
        sa.Column("path", text(), nullable=False),
        sa.Column("key_id", text(), nullable=True),
        sa.Column("password_id", text(), nullable=True),
        sa.Column("written_at", sqlmodel.sql.sqltypes.UTCDateTime(), nullable=False),
        sa.PrimaryKeyConstraint("id"),
        sa.Column("state", text(), server_default="active", nullable=False),
        sa.Column("retired_at", sqlmodel.sql.sqltypes.UTCDateTime(), nullable=True),
        sa.Column("size", sa.BigInteger(), nullable=True),
        sa.Column("sha1", text(), nullable=True),
        sa.Column("remote_id", text(), nullable=True),
        sa.Column("remote_path", text(), nullable=True),
        sa.Column("uploaded_at", sqlmodel.sql.sqltypes.UTCDateTime(), nullable=True),
        sa.UniqueConstraint("path", "key_id"),
    )


def downgrade() -> None:
    op.drop_table("discard_packs")
