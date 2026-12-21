"""unmask word decisions: (fork) 打码还原的全库人工判定 (unmask_word_decisions)

Revision ID: 4a864285e72b
Revises: d3b8f1a6c9e2
Create Date: 2026-12-21 02:14:56.599902
"""

from collections.abc import Sequence

import sqlalchemy as sa
import sqlmodel
from alembic import op

# revision identifiers, used by Alembic.
revision: str = "4a864285e72b"
down_revision: str | None = "d3b8f1a6c9e2"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "unmask_word_decisions",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("word_key", sqlmodel.sql.sqltypes.AutoString(), nullable=False),
        sa.Column(
            "action", sa.Enum("FILL", "KEEP_MASKED", "SKIP_CATEGORY", name="unmaskdecisionaction"), nullable=False
        ),
        sa.Column("word", sqlmodel.sql.sqltypes.AutoString(), nullable=True),
        sa.Column("decided_by", sqlmodel.sql.sqltypes.AutoString(), nullable=False),
        sa.Column("note", sqlmodel.sql.sqltypes.AutoString(), nullable=True),
        sa.Column("code_version", sqlmodel.sql.sqltypes.AutoString(), nullable=False),
        sa.Column("created_at", sqlmodel.sql.sqltypes.UTCDateTime(), nullable=False),
        sa.Column("superseded_at", sqlmodel.sql.sqltypes.UTCDateTime(), nullable=True),
        sa.Column("superseded_by", sa.Integer(), nullable=True),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index(
        op.f("ix_unmask_word_decisions_superseded_at"), "unmask_word_decisions", ["superseded_at"], unique=False
    )
    op.create_index(op.f("ix_unmask_word_decisions_word_key"), "unmask_word_decisions", ["word_key"], unique=False)
    op.create_index(
        "uq_unmask_word_decisions_current",
        "unmask_word_decisions",
        ["word_key"],
        unique=True,
        sqlite_where=sa.text("superseded_at IS NULL"),
    )


def downgrade() -> None:
    op.drop_index(
        "uq_unmask_word_decisions_current",
        table_name="unmask_word_decisions",
        sqlite_where=sa.text("superseded_at IS NULL"),
    )
    op.drop_index(op.f("ix_unmask_word_decisions_word_key"), table_name="unmask_word_decisions")
    op.drop_index(op.f("ix_unmask_word_decisions_superseded_at"), table_name="unmask_word_decisions")
    op.drop_table("unmask_word_decisions")
