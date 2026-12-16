"""review rejudge frozen previews

Revision ID: e51ce5a981f8
Revises: 7c3e91d2a5b8
Create Date: 2026-12-15 20:57:21.968846
"""

from collections.abc import Sequence

import sqlalchemy as sa
import sqlmodel
from alembic import op

# revision identifiers, used by Alembic.
revision: str = "e51ce5a981f8"
down_revision: str | None = "7c3e91d2a5b8"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "review_rejudge_previews",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("kind", sqlmodel.sql.sqltypes.AutoString(), nullable=False),
        sa.Column("scope", sa.JSON(), nullable=False),
        sa.Column("rows", sa.JSON(), nullable=False),
        sa.Column("created_at", sqlmodel.sql.sqltypes.UTCDateTime(), nullable=False),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index("ix_review_rejudge_previews_created", "review_rejudge_previews", ["created_at"], unique=False)


def downgrade() -> None:
    op.drop_index("ix_review_rejudge_previews_created", table_name="review_rejudge_previews")
    op.drop_table("review_rejudge_previews")
