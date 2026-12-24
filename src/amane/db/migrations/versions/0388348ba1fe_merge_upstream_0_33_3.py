"""merge upstream 0.33.3

Revision ID: 0388348ba1fe
Revises: 8e05a9f41d9f, fba1fbdf3649
Create Date: 2026-12-24 01:30:20.395382
"""

from collections.abc import Sequence

# revision identifiers, used by Alembic.
revision: str = "0388348ba1fe"
down_revision: str | None = ("8e05a9f41d9f", "fba1fbdf3649")
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    pass


def downgrade() -> None:
    pass
