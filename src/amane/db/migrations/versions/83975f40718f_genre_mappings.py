"""genre mappings

Revision ID: 83975f40718f
Revises: b3d91c7a2e45
Create Date: 2026-12-09 03:32:51.180473
"""

from collections.abc import Sequence

import sqlalchemy as sa
import sqlmodel
from alembic import op

# revision identifiers, used by Alembic.
revision: str = "83975f40718f"
down_revision: str | None = "b3d91c7a2e45"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "genre_mappings",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("match_key", sqlmodel.sql.sqltypes.AutoString(), nullable=False),
        sa.Column("source_name", sqlmodel.sql.sqltypes.AutoString(), nullable=False),
        sa.Column("action", sa.Enum("MAP", "ATTR", "KEEP", "REVIEW", name="genremappingaction"), nullable=False),
        sa.Column("code", sqlmodel.sql.sqltypes.AutoString(), nullable=True),
        sa.Column("keep_name", sqlmodel.sql.sqltypes.AutoString(), nullable=True),
        sa.Column("origin", sa.Enum("SEED", "RULE", "LLM", "MANUAL", name="genremappingorigin"), nullable=False),
        sa.Column("confidence", sa.Float(), nullable=False),
        sa.Column("reason", sqlmodel.sql.sqltypes.AutoString(), server_default="", nullable=False),
        sa.Column("raw_names", sa.JSON(), server_default=sa.text("'[]'"), nullable=False),
        sa.Column("created_at", sqlmodel.sql.sqltypes.UTCDateTime(), nullable=False),
        sa.Column("updated_at", sqlmodel.sql.sqltypes.UTCDateTime(), nullable=False),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index(op.f("ix_genre_mappings_action"), "genre_mappings", ["action"], unique=False)
    op.create_index(op.f("ix_genre_mappings_match_key"), "genre_mappings", ["match_key"], unique=True)
    op.create_index(op.f("ix_genre_mappings_origin"), "genre_mappings", ["origin"], unique=False)
    op.create_table(
        "genre_name_overrides",
        sa.Column("code", sqlmodel.sql.sqltypes.AutoString(), nullable=False),
        sa.Column("zh_cn", sqlmodel.sql.sqltypes.AutoString(), nullable=True),
        sa.Column("zh_tw", sqlmodel.sql.sqltypes.AutoString(), nullable=True),
        sa.Column("updated_at", sqlmodel.sql.sqltypes.UTCDateTime(), nullable=False),
        sa.PrimaryKeyConstraint("code"),
    )


def downgrade() -> None:
    op.drop_table("genre_name_overrides")
    op.drop_index(op.f("ix_genre_mappings_origin"), table_name="genre_mappings")
    op.drop_index(op.f("ix_genre_mappings_match_key"), table_name="genre_mappings")
    op.drop_index(op.f("ix_genre_mappings_action"), table_name="genre_mappings")
    op.drop_table("genre_mappings")
