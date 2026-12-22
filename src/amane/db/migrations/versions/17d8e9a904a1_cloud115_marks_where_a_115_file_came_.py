"""cloud115_marks: 115 文件归档前的位置与用户的标注

Revision ID: 17d8e9a904a1
Revises: a4d1f7c2b908
Create Date: 2026-12-22 04:01:44.362564
"""

from collections.abc import Sequence

import sqlalchemy as sa
import sqlmodel
from alembic import op

# revision identifiers, used by Alembic.
revision: str = "17d8e9a904a1"
down_revision: str | None = "a4d1f7c2b908"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "cloud115_marks",
        sa.Column("file_id", sqlmodel.sql.sqltypes.AutoString(), nullable=False),
        sa.Column("origin", sqlmodel.sql.sqltypes.AutoString(), nullable=True),
        sa.Column("version", sqlmodel.sql.sqltypes.AutoString(), nullable=True),
        sa.Column("manual_number", sqlmodel.sql.sqltypes.AutoString(), nullable=True),
        sa.Column("hold", sa.Boolean(), server_default=sa.text("0"), nullable=False),
        sa.Column("updated_at", sqlmodel.sql.sqltypes.UTCDateTime(), nullable=False),
        sa.PrimaryKeyConstraint("file_id"),
    )
    # 已有的手动番号与「不整理」标记只在索引行上, 抄一份过来, 之后索引行重建时才补得回去.
    op.execute(
        "INSERT INTO cloud115_marks (file_id, manual_number, hold, updated_at) "
        "SELECT id, manual_number, hold, CURRENT_TIMESTAMP FROM cloud115_files WHERE manual_number IS NOT NULL OR hold"
    )


def downgrade() -> None:
    op.drop_table("cloud115_marks")
