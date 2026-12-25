"""(fork) 任务号只增不复用: 持久的已用最大任务号.

起点取主库所有任务号列 (列名含 ``task_id``) 与 ``tasks.id`` 出现过的最大值.

Revision ID: b7f41c9a2e60
Revises: 196dbbb7c0b7
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "b7f41c9a2e60"
down_revision: str | None = "196dbbb7c0b7"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "task_id_counter",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("last", sa.Integer(), nullable=False),
        sa.Column("side_scanned", sa.Boolean(), nullable=False),
        sa.PrimaryKeyConstraint("id"),
    )
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    columns = [("tasks", "id")] + [
        (table, column["name"])
        for table in inspector.get_table_names()
        for column in inspector.get_columns(table)
        if "task_id" in column["name"]
    ]
    floor = 0
    for table, column in columns:
        value = bind.execute(sa.text(f'SELECT max("{column}") FROM "{table}"')).scalar()
        if isinstance(value, int):
            floor = max(floor, value)
    bind.execute(sa.text("INSERT INTO task_id_counter (id, last, side_scanned) VALUES (1, :last, 0)"), {"last": floor})


def downgrade() -> None:
    op.drop_table("task_id_counter")
