"""directors.match_key: 导演接入分类重名查重

Revision ID: d7a41c9e5b28
Revises: d7a3e9b1c4f6
Create Date: 2026-12-09 23:00:00.000000
"""

from collections.abc import Sequence

import sqlalchemy as sa
import sqlmodel
from alembic import op

from amane.utils.name_key import match_key

# revision identifiers, used by Alembic.
revision: str = "d7a41c9e5b28"
down_revision: str | None = "d7a3e9b1c4f6"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_BATCH = 5000


def upgrade() -> None:
    op.add_column(
        "directors", sa.Column("match_key", sqlmodel.sql.sqltypes.AutoString(), server_default="", nullable=False)
    )
    bind = op.get_bind()
    rows = bind.execute(sa.text("SELECT id, name FROM directors")).all()
    update = sa.text("UPDATE directors SET match_key = :key WHERE id = :id")
    for start in range(0, len(rows), _BATCH):
        bind.execute(update, [{"id": row_id, "key": match_key(name)} for row_id, name in rows[start : start + _BATCH]])
    op.create_index(op.f("ix_directors_match_key"), "directors", ["match_key"], unique=False)


def downgrade() -> None:
    op.drop_index(op.f("ix_directors_match_key"), table_name="directors")
    op.drop_column("directors", "match_key")
