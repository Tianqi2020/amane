"""merge upstream 0.33.1

Revision ID: 76959a3891ff
Revises: 335d6ba6c277, 825e6faadb74
Create Date: 2026-12-17 12:49:38.746526
"""

from collections.abc import Sequence

# revision identifiers, used by Alembic.
revision: str = "76959a3891ff"
down_revision: str | None = ("335d6ba6c277", "825e6faadb74")
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    pass


def downgrade() -> None:
    pass
