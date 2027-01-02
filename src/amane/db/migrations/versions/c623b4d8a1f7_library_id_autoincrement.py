"""(fork, Q623) 媒体库编号只增不复用

删掉的库留下的整理记录按库号关联, 编号复用会记到新库名下. 重建 ``libraries`` 表加 AUTOINCREMENT, 行内容与编号不变;
起点取现有库号与各表、任务参数里出现过的库号最大值. 不删不改任何记录.

Revision ID: c623b4d8a1f7
Revises: c556e1a4b8d2
Create Date: 2027-01-01 00:00:00
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "c623b4d8a1f7"
down_revision: str | None = "c556e1a4b8d2"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    with op.batch_alter_table("libraries", recreate="always", table_kwargs={"sqlite_autoincrement": True}):
        pass
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    queries = ['SELECT max(id) FROM "libraries"']
    for table in inspector.get_table_names():
        queries += [
            f'SELECT max("{column["name"]}") FROM "{table}" WHERE typeof("{column["name"]}") = \'integer\''
            for column in inspector.get_columns(table)
            if "library_id" in column["name"]
        ]
    queries.append("SELECT max(json_extract(payload, '$.library_id')) FROM tasks WHERE json_valid(payload)")
    found = (bind.execute(sa.text(query)).scalar() for query in queries)
    floor = max((value for value in found if isinstance(value, int)), default=0)
    bind.execute(sa.text("DELETE FROM sqlite_sequence WHERE name = 'libraries'"))
    bind.execute(sa.text("INSERT INTO sqlite_sequence (name, seq) VALUES ('libraries', :seq)"), {"seq": floor})


def downgrade() -> None:
    with op.batch_alter_table("libraries", recreate="always", table_kwargs={"sqlite_autoincrement": False}):
        pass
