"""series catalog shown formats: (fork) 系列清单记住用户选的画面形态 (2D / VR)

Revision ID: 659ac7cc9ec5
Revises: e3a7c41f9b20
Create Date: 2026-12-20 01:44:13.226184
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision: str = "659ac7cc9ec5"
down_revision: str | None = "e3a7c41f9b20"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column("series_catalogs", sa.Column("shown_formats", sa.JSON(), nullable=True))


def downgrade() -> None:
    op.drop_column("series_catalogs", "shown_formats")
