"""series catalog sources: (fork) 系列清单并入 MGStage 一览, 记住用户选的来源网站 (DMM / MGSTAGE)

Revision ID: 4bb83b9c3c2b
Revises: 659ac7cc9ec5
Create Date: 2026-12-20 02:25:25.725189
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision: str = "4bb83b9c3c2b"
down_revision: str | None = "659ac7cc9ec5"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column("series_catalog_works", sa.Column("listed_on", sa.JSON(), server_default="{}", nullable=False))
    op.add_column("series_catalogs", sa.Column("shown_sources", sa.JSON(), nullable=True))
    op.add_column("series_catalogs", sa.Column("mgstage_series", sa.String(), nullable=True))
    op.add_column("series_catalogs", sa.Column("mgstage_initialized", sa.Boolean(), server_default="0", nullable=False))
    # 已有作品都来自 DMM 的一览: 按 in_source 记下 DMM 是否仍列出.
    op.execute(
        "UPDATE series_catalog_works SET listed_on = "
        "CASE WHEN in_source THEN '{\"dmm\": true}' ELSE '{\"dmm\": false}' END"
    )


def downgrade() -> None:
    op.drop_column("series_catalogs", "mgstage_initialized")
    op.drop_column("series_catalogs", "mgstage_series")
    op.drop_column("series_catalogs", "shown_sources")
    op.drop_column("series_catalog_works", "listed_on")
