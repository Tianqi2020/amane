"""review suggestions: 大模型对共演 / 演员资料来源待审的建议 (建议批量确认)

Revision ID: e3a7c41f9b20
Revises: d27e4b9a6c13
Create Date: 2026-12-19 12:00:00.000000
"""

from collections.abc import Sequence

import sqlalchemy as sa
import sqlmodel
from alembic import op

# revision identifiers, used by Alembic.
revision: str = "e3a7c41f9b20"
down_revision: str | None = "d27e4b9a6c13"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "review_suggestions",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("kind", sa.Enum("COSTAR", "ACTOR_SOURCE", name="reviewsuggestionkind"), nullable=False),
        sa.Column("subject_id", sa.Integer(), nullable=False),
        sa.Column("subject_key", sa.String(), nullable=False),
        sa.Column("choice", sa.String(), nullable=False),
        sa.Column("confidence", sa.Float(), nullable=False),
        sa.Column("reason", sa.String(), nullable=False),
        sa.Column("model", sa.String(), nullable=True),
        sa.Column("created_at", sqlmodel.sql.sqltypes.UTCDateTime(), nullable=False),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("kind", "subject_id", "subject_key", name="uq_review_suggestions_subject"),
    )
    op.create_index("ix_review_suggestions_kind", "review_suggestions", ["kind"])


def downgrade() -> None:
    op.drop_index("ix_review_suggestions_kind", table_name="review_suggestions")
    op.drop_table("review_suggestions")
