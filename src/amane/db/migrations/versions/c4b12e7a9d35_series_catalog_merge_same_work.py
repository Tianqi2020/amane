"""series catalog: merge entries that are the same work

同一清单里同一个 cid (或番号修正后相同) 的多条作品并成一条: 配信 cid 拆出的番号带门店码 / 商品尾巴 (``55T28-582``,
``SSIS00195RE-1``), DMM 与 r18.dev 对同一 cid 给出不同番号. 之后每次刷新清单也会做同样的并条 (``apply_series_works``).
人工判定的种类原样保留; 其余作品的种类在下次重判时更新.

判定与选号规则是本文件内的固定快照 (取自 ``amane.crawlers.series_numbers`` / ``work_number``), 不引用应用代码:
以后规则再改, 旧库重放这条迁移的结果不变.

**不可逆**: 多余行被删除, 合并进保留行的字段也分不回去. downgrade 在清单里还有作品时直接报错; 退回请停掉程序,
用升级前自动备份 ``*.pre-migrate-*.bak`` 换回主库 (并删除 ``-wal`` / ``-shm``).

Revision ID: c4b12e7a9d35
Revises: e7c2a9d41b58
Create Date: 2026-12-17 20:00:00.000000
"""

import json
import re
from collections import defaultdict
from collections.abc import Mapping, Sequence
from typing import Any

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision: str = "c4b12e7a9d35"
down_revision: str | None = "e7c2a9d41b58"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_JSON = ("actors", "category_ids")
_COLUMNS = (
    "id", "catalog_id", "number", "content_id", "title", "release", "cover_url", "actors", "first_seen_at", "is_new",
    "in_source", "kind", "kind_source", "kind_reason", "kind_of", "kind_version", "runtime_mins", "category_ids",
)  # fmt: skip


_FILL = ("content_id", "title", "release", "cover_url", "actors", "runtime_mins", "category_ids")
_KIND = ("kind", "kind_source", "kind_reason", "kind_of", "kind_version")

_JAPANESE = re.compile(r"[\u3040-\u30ff\u3400-\u9fff]")
_TITLE_MARKS = re.compile(r"【[^】]*】|（[^）]*）|\([^)]*\)|\[[^\]]*\]")
_CID_STORE = re.compile(r"^(?:[a-z]_\d+(?=[a-z])|\d+(?=[a-z]))")
_CID_LABEL_SUFFIX = re.compile(r"(?:so|sp|tk|hd|hhb|hib)$")
_STORE_PREFIX = re.compile(r"^[a-z]_\d+(?=[a-z])")
_NUMBER_PARTS = re.compile(r"^\d*([a-z]+)[-_ ]?(\d+)(?:so|sp|tk|hd)?$")
_DIGIT_LABEL = re.compile(r"^\d*([a-z][a-z\d]*)[-_ ](\d+)$")
_PRODUCT_TAIL = re.compile(r"^(\d*[a-z]+)(\d{3,5})([a-z]+)[-_ ](\d{1,2})$")
_STORE_TAIL = re.compile(r"^\d+([a-z]+)[-_ ]?(\d+)[a-z]{1,2}$")


def _load(value: Any) -> Any:
    return json.loads(value) if isinstance(value, str) else value


def _canonical_number(raw: str) -> str:
    text = _STORE_PREFIX.sub("", raw.strip().lower())
    match = _NUMBER_PARTS.match(text) or _DIGIT_LABEL.match(text)
    if match is None:
        return raw.strip().upper()
    return f"{match.group(1).upper()}-{int(match.group(2)):03d}"


def _repair_number(raw: str) -> str:
    text = raw.strip().lower()
    match = _PRODUCT_TAIL.match(text) or _STORE_TAIL.match(text)
    if match is not None:
        return _canonical_number(f"{match.group(1)}-{int(match.group(2))}")
    if text[:1].isdigit() or (_NUMBER_PARTS.match(_STORE_PREFIX.sub("", text)) is None and _DIGIT_LABEL.match(text)):
        return _canonical_number(raw)
    return raw.strip().upper()


def _cid_number(content_id: str | None) -> str | None:
    if not content_id:
        return None
    core = _CID_STORE.sub("", content_id.strip().lower())
    core = _CID_LABEL_SUFFIX.sub("", core)
    result = _canonical_number(core)
    return result if re.fullmatch(r"[A-Z][A-Z\d]*-\d+", result) else None


def _group_same_work(items: Sequence[tuple[str, str | None]]) -> list[list[int]]:
    """同 cid 或修正后同番号的下标并成一组 (传递), 只返回 >= 2 条的组."""
    parent = list(range(len(items)))

    def find(i: int) -> int:
        while parent[i] != i:
            parent[i] = parent[parent[i]]
            i = parent[i]
        return i

    seen: dict[tuple[str, str], int] = {}
    for index, (number, content_id) in enumerate(items):
        keys = [("n", _repair_number(number))]
        if content_id:
            keys.append(("c", content_id.strip().lower()))
        for key in keys:
            other = seen.setdefault(key, index)
            if other != index:
                parent[find(index)] = find(other)
    groups: dict[int, list[int]] = {}
    for index in range(len(items)):
        groups.setdefault(find(index), []).append(index)
    return [g for g in groups.values() if len(g) >= 2]


def _pick_primary(items: Sequence[tuple[str, str | None]], members: Sequence[int]) -> int:
    def rank(index: int) -> tuple[int, int, int, str]:
        number, content_id = items[index]
        repaired = _repair_number(number)
        want = _cid_number(content_id)
        return (
            0 if want is not None and repaired == want else 1,
            0 if repaired == number.strip().upper() else 1,
            len(number),
            number,
        )

    return min(members, key=rank)


def _has_japanese(title: str) -> bool:
    return _JAPANESE.search(_TITLE_MARKS.sub("", title)) is not None


def _preferred_title(primary: str | None, other: str | None) -> str | None:
    if not primary:
        return other or primary
    if other and not _has_japanese(primary) and _has_japanese(other):
        return other
    return primary


def _merge_columns(rows: Sequence[Mapping[str, Any]], keep: int) -> dict[str, Any]:
    """几行并成 ``rows[keep]``: 缺的字段互补, 首见取最早, 新 / 仍列出取或, 人工种类优先."""
    base = rows[keep]
    out: dict[str, Any] = {"number": _repair_number(base["number"])}
    for column in _FILL:
        out[column] = base.get(column)
        if not out[column]:
            out[column] = next((r[column] for r in rows if r.get(column)), out[column])
    for row in rows:
        out["title"] = _preferred_title(out["title"], row.get("title"))
    out["first_seen_at"] = min((r["first_seen_at"] for r in rows if r.get("first_seen_at") is not None), default=None)
    out["is_new"] = any(r.get("is_new") for r in rows)
    out["in_source"] = any(r.get("in_source") for r in rows)
    manual = next((r for r in rows if str(r.get("kind_source")).upper() == "MANUAL"), None)
    for column in _KIND:
        out[column] = (manual if manual is not None else base).get(column)
    return out


def upgrade() -> None:
    bind = op.get_bind()
    by_catalog: dict[int, list[dict[str, Any]]] = defaultdict(list)
    for row in bind.execute(sa.text(f"SELECT {', '.join(_COLUMNS)} FROM series_catalog_works ORDER BY id")).mappings():
        item = dict(row)
        for column in _JSON:
            item[column] = _load(item[column]) or []
        by_catalog[item["catalog_id"]].append(item)
    for rows in by_catalog.values():
        items = [(r["number"], r["content_id"]) for r in rows]
        for members in _group_same_work(items):
            keep = _pick_primary(items, members)
            merged = _merge_columns([rows[i] for i in members], members.index(keep))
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
    if op.get_bind().execute(sa.text("SELECT 1 FROM series_catalog_works LIMIT 1")).first() is not None:
        raise RuntimeError(
            "迁移 c4b12e7a9d35 不可逆: 升级时删掉了同一作品的多余行, 无法还原. "
            "要退回旧版本, 请停掉程序, 用升级前自动备份 *.pre-migrate-*.bak 换回主库 (删除 -wal / -shm)."
        )
