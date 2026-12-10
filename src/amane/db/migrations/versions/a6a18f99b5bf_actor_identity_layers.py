"""演员身份核对: 待审行 actor_field_reviews、判定记录 actor_identity_records、纠正记录 actor_corrections

Revision ID: a6a18f99b5bf
Revises: 8c353bc6807f
Create Date: 2026-12-10 09:00:00.000000
"""

from collections.abc import Sequence

import sqlalchemy as sa
import sqlmodel
from alembic import op

# revision identifiers, used by Alembic.
revision: str = "a6a18f99b5bf"
down_revision: str | None = "8c353bc6807f"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "actor_field_reviews",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("actor_id", sa.Integer(), nullable=False),
        sa.Column("field", sqlmodel.sql.sqltypes.AutoString(), nullable=False),
        sa.Column("kind", sa.Enum("CONFLICT", "SUSPECT", "UNVERIFIED", name="actorfieldreviewkind"), nullable=False),
        sa.Column("status", sa.Enum("PENDING", "RESOLVED", name="actorfieldreviewstatus"), nullable=False),
        sa.Column("candidates", sa.JSON(), nullable=False),
        sa.Column("kept_value", sa.JSON(), nullable=True),
        sa.Column("reason", sqlmodel.sql.sqltypes.AutoString(), nullable=False),
        sa.Column("created_at", sqlmodel.sql.sqltypes.UTCDateTime(), nullable=False),
        sa.Column("updated_at", sqlmodel.sql.sqltypes.UTCDateTime(), nullable=False),
        sa.ForeignKeyConstraint(["actor_id"], ["actors.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("actor_id", "field", name="uq_actor_field_reviews_actor_field"),
    )
    op.create_index(op.f("ix_actor_field_reviews_actor_id"), "actor_field_reviews", ["actor_id"], unique=False)
    op.create_index(op.f("ix_actor_field_reviews_status"), "actor_field_reviews", ["status"], unique=False)

    op.create_table(
        "actor_identity_records",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("actor_id", sa.Integer(), nullable=False),
        sa.Column("site", sqlmodel.sql.sqltypes.AutoString(), nullable=False),
        sa.Column("evidence", sqlmodel.sql.sqltypes.AutoString(), nullable=False),
        sa.Column("status", sqlmodel.sql.sqltypes.AutoString(), nullable=False),
        sa.Column("common_films", sa.Integer(), nullable=False),
        sa.Column("listed_films", sa.Integer(), nullable=False),
        sa.Column("reason", sqlmodel.sql.sqltypes.AutoString(), nullable=False),
        sa.Column("detail", sa.JSON(), nullable=False),
        sa.Column("snapshot_fetched_at", sqlmodel.sql.sqltypes.AutoString(), nullable=True),
        sa.Column("assessed_at", sqlmodel.sql.sqltypes.UTCDateTime(), nullable=False),
        sa.ForeignKeyConstraint(["actor_id"], ["actors.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("actor_id", "site", name="uq_actor_identity_records_actor_site"),
    )
    op.create_index(op.f("ix_actor_identity_records_actor_id"), "actor_identity_records", ["actor_id"], unique=False)
    op.create_table(
        "actor_corrections",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("batch_id", sqlmodel.sql.sqltypes.AutoString(), nullable=False),
        sa.Column("actor_id", sa.Integer(), nullable=False),
        sa.Column("kind", sqlmodel.sql.sqltypes.AutoString(), nullable=False),
        sa.Column("target", sqlmodel.sql.sqltypes.AutoString(), nullable=False),
        sa.Column("old_value", sa.JSON(), nullable=True),
        sa.Column("new_value", sa.JSON(), nullable=True),
        sa.Column("old_position", sa.Integer(), nullable=True),
        sa.Column("reason", sqlmodel.sql.sqltypes.AutoString(), nullable=False),
        sa.Column("evidence", sa.JSON(), nullable=False),
        sa.Column("applied_by", sqlmodel.sql.sqltypes.AutoString(), nullable=False),
        sa.Column("created_at", sqlmodel.sql.sqltypes.UTCDateTime(), nullable=False),
        sa.Column("reverted_at", sqlmodel.sql.sqltypes.UTCDateTime(), nullable=True),
        sa.ForeignKeyConstraint(["actor_id"], ["actors.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index(op.f("ix_actor_corrections_actor_id"), "actor_corrections", ["actor_id"], unique=False)
    op.create_index(op.f("ix_actor_corrections_batch_id"), "actor_corrections", ["batch_id"], unique=False)


def downgrade() -> None:
    op.drop_index(op.f("ix_actor_corrections_batch_id"), table_name="actor_corrections")
    op.drop_index(op.f("ix_actor_corrections_actor_id"), table_name="actor_corrections")
    op.drop_table("actor_corrections")
    op.drop_index(op.f("ix_actor_identity_records_actor_id"), table_name="actor_identity_records")
    op.drop_table("actor_identity_records")
    op.drop_index(op.f("ix_actor_field_reviews_status"), table_name="actor_field_reviews")
    op.drop_index(op.f("ix_actor_field_reviews_actor_id"), table_name="actor_field_reviews")
    op.drop_table("actor_field_reviews")
