"""lineage pointer + identity review prev_state: 第二层指针与「是旧 NFO / 网上那部」的撤销状态.

- ``metadata.lineage_judgment_id``: 指向第二层 (lineage.db) 里当前生效的身份判定.
- ``identity_reviews.prev_state``: 用户点选前的状态, 撤销时按它恢复.
- 数据库版本前进: 交接脚本核对「打包程序里有没有数据库当前版本的迁移」, 旧包 (不认识 NFO / ONLINE 两个新 resolution 值) 会被拦下.

downgrade: NFO / ONLINE 的 resolution 改回 CONFIRMED, 去掉 raw 快照里 ``_identity`` 的 ``released`` 标记 (只删标记, 不动数据),
再删两列.
删列用 SQLite 原生 ``DROP COLUMN``, 不用 batch 整表重建: 重建靠反射, 会丢掉 ``ix_metadata_number`` 的
``COLLATE NOCASE`` 和 ``ix_metadata_updated_at_id`` 的 ``DESC`` (fork).

Revision ID: e1f4a9c7b3d2
Revises: 666eb4005246
Create Date: 2026-12-11 22:00:00.000000
"""

import json
from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision: str = "e1f4a9c7b3d2"
down_revision: str | None = "666eb4005246"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    with op.batch_alter_table("metadata") as batch_op:
        batch_op.add_column(sa.Column("lineage_judgment_id", sa.Integer(), nullable=True))
    with op.batch_alter_table("identity_reviews") as batch_op:
        batch_op.add_column(sa.Column("prev_state", sa.JSON(), nullable=True))


def downgrade() -> None:
    conn = op.get_bind()
    conn.execute(sa.text("UPDATE identity_reviews SET resolution = 'CONFIRMED' WHERE resolution IN ('NFO', 'ONLINE')"))
    rows = conn.execute(sa.text("SELECT id, raw FROM metadata WHERE raw LIKE '%\"released\"%'")).fetchall()
    for row_id, raw in rows:
        data = json.loads(raw) if isinstance(raw, str) else raw
        changed = False
        for snap in (data or {}).values():
            mark = snap.get("_identity") if isinstance(snap, dict) else None
            if isinstance(mark, dict) and mark.get("state") == "released":
                del snap["_identity"]
                changed = True
        if changed:
            conn.execute(
                sa.text("UPDATE metadata SET raw = :raw WHERE id = :id"),
                {"raw": json.dumps(data, ensure_ascii=False), "id": row_id},
            )
    op.drop_column("identity_reviews", "prev_state")
    op.drop_column("metadata", "lineage_judgment_id")
