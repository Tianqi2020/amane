"""series catalog work kind

Revision ID: 825e6faadb74
Revises: c9d52a7f3b01
Create Date: 2026-12-17 01:10:17.763213
"""

from collections.abc import Sequence

import sqlalchemy as sa
import sqlmodel
from alembic import op

# revision identifiers, used by Alembic.
revision: str = "825e6faadb74"
down_revision: str | None = "c9d52a7f3b01"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    with op.batch_alter_table("series_catalog_works", schema=None) as batch_op:
        batch_op.add_column(
            sa.Column(
                "kind",
                sa.Enum("ORIGINAL", "SPLIT", "COMPILATION", "REISSUE", "EDITION", name="seriesworkkind"),
                server_default="ORIGINAL",
                nullable=False,
            )
        )
        batch_op.add_column(
            sa.Column("kind_source", sa.Enum("RULE", "LLM", "MANUAL", name="serieskindsource"), nullable=True)
        )
        batch_op.add_column(sa.Column("kind_reason", sqlmodel.sql.sqltypes.AutoString(), nullable=True))
        batch_op.add_column(sa.Column("kind_of", sqlmodel.sql.sqltypes.AutoString(), nullable=True))
        batch_op.add_column(sa.Column("kind_version", sa.Integer(), server_default="0", nullable=False))
        batch_op.add_column(sa.Column("runtime_mins", sa.Integer(), nullable=True))
        batch_op.add_column(sa.Column("category_ids", sa.JSON(), nullable=True))
        batch_op.add_column(sa.Column("traits_checked", sa.Boolean(), server_default="0", nullable=False))


def downgrade() -> None:
    with op.batch_alter_table("series_catalog_works", schema=None) as batch_op:
        batch_op.drop_column("traits_checked")
        batch_op.drop_column("category_ids")
        batch_op.drop_column("runtime_mins")
        batch_op.drop_column("kind_version")
        batch_op.drop_column("kind_of")
        batch_op.drop_column("kind_reason")
        batch_op.drop_column("kind_source")
        batch_op.drop_column("kind")
