"""actor site ids: 影片来源署名时给出的女优站点编号 (actor_site_ids)

Revision ID: a7d3e91b5c24
Revises: 3a8063fa7e7d
Create Date: 2026-12-18 18:00:00.000000
"""

from collections.abc import Sequence

import sqlalchemy as sa
import sqlmodel
from alembic import op

# revision identifiers, used by Alembic.
revision: str = "a7d3e91b5c24"
down_revision: str | None = "3a8063fa7e7d"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "actor_site_ids",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("actor_id", sa.Integer(), nullable=False),
        sa.Column("site", sqlmodel.sql.sqltypes.AutoString(), nullable=False),
        sa.Column("site_person_id", sqlmodel.sql.sqltypes.AutoString(), nullable=False),
        sa.Column("name", sqlmodel.sql.sqltypes.AutoString(), nullable=False),
        sa.Column("films", sa.Integer(), nullable=False),
        sa.Column("first_seen_at", sqlmodel.sql.sqltypes.UTCDateTime(), nullable=False),
        sa.Column("last_seen_at", sqlmodel.sql.sqltypes.UTCDateTime(), nullable=False),
        sa.ForeignKeyConstraint(["actor_id"], ["actors.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("actor_id", "site", "site_person_id", name="uq_actor_site_ids_actor_site_person"),
    )
    op.create_index(op.f("ix_actor_site_ids_actor_id"), "actor_site_ids", ["actor_id"], unique=False)


def downgrade() -> None:
    op.drop_index(op.f("ix_actor_site_ids_actor_id"), table_name="actor_site_ids")
    op.drop_table("actor_site_ids")
