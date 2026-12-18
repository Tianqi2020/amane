"""series catalog: merge entries that are the same work

同一清单里同一个 cid (或番号修正后相同) 的多条作品并成一条: 配信 cid 拆出的番号带门店码 / 商品尾巴 (``55T28-582``,
``SSIS00195RE-1``), DMM 与 r18.dev 对同一 cid 给出不同番号. 判定与选号见 ``amane.crawlers.series_numbers``,
之后每次刷新清单也会做同样的并条 (``apply_series_works``). 人工判定的种类原样保留; 其余作品的种类在下次重判时更新.

Revision ID: c4b12e7a9d35
Revises: 76959a3891ff
Create Date: 2026-12-17 20:00:00.000000
"""

import json
from collections import defaultdict
from collections.abc import Sequence
from typing import Any

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision: str = "c4b12e7a9d35"
down_revision: str | None = "76959a3891ff"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_JSON = ("actors", "category_ids")
_COLUMNS = (
    "id", "catalog_id", "number", "content_id", "title", "release", "cover_url", "actors", "first_seen_at", "is_new",
    "in_source", "kind", "kind_source", "kind_reason", "kind_of", "kind_version", "runtime_mins", "category_ids",
)  # fmt: skip


def _load(value: Any) -> Any:
    return json.loads(value) if isinstance(value, str) else value


def upgrade() -> None:
    from amane.crawlers.series_numbers import group_same_work, merge_columns, pick_primary

    bind = op.get_bind()
    by_catalog: dict[int, list[dict[str, Any]]] = defaultdict(list)
    for row in bind.execute(sa.text(f"SELECT {', '.join(_COLUMNS)} FROM series_catalog_works ORDER BY id")).mappings():
        item = dict(row)
        for column in _JSON:
            item[column] = _load(item[column]) or []
        by_catalog[item["catalog_id"]].append(item)
    for rows in by_catalog.values():
        items = [(r["number"], r["content_id"]) for r in rows]
        for members in group_same_work(items):
            keep = pick_primary(items, members)
            merged = merge_columns([rows[i] for i in members], members.index(keep))
            drop_ids = [rows[i]["id"] for i in members if i != keep]
            for drop_id in drop_ids:
                bind.execute(sa.text("DELETE FROM series_catalog_works WHERE id = :id"), {"id": drop_id})
            params = {k: (json.dumps(v, ensure_ascii=False) if k in _JSON else v) for k, v in merged.items()}
            assignments = ", ".join(f"{column} = :{column}" for column in params)
            bind.execute(
                sa.text(f"UPDATE series_catalog_works SET {assignments} WHERE id = :id"),
                {**params, "id": rows[keep]["id"]},
            )


def downgrade() -> None:
    pass
