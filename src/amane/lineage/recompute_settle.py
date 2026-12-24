"""(fork) 离线采用写库后, 把这部片的重算结果记成现在的实情 (否则「有差异」一直挂在待处理里)."""

from __future__ import annotations

import json
from collections.abc import Mapping
from typing import TYPE_CHECKING, Any

from . import append_only as ao
from .recompute import RESULTS, save_results, stored_values, unpack_detail

if TYPE_CHECKING:
    from ..db.models import Metadata
    from .store import LineageStore

_ROW_META = frozenset({"id", "created_at", "superseded_at", "superseded_by", "source", "decided_by", "code_version"})


def _plain(value: Any) -> Any:
    value = json.loads(json.dumps(value, ensure_ascii=False, default=str))
    return None if value in ("", [], {}) else value


def unadopted_fields(changed: list[str], detail: Mapping[str, Any], current: Mapping[str, Any]) -> list[str]:
    """采用之后仍原样没动、而候选确实多出东西的字段. 值变了 (哪怕与候选写法不同: 现行流程重新生成的) 或候选只少不多的不算."""
    left: list[str] = []
    for name in changed:
        diff = detail.get(name)
        if not isinstance(diff, Mapping):
            continue
        before, wanted, now = _plain(diff.get("stored")), _plain(diff.get("candidate")), _plain(current.get(name))
        if now == wanted or now != before:
            continue
        if isinstance(before, dict) and isinstance(wanted or {}, dict) and (wanted or {}).items() <= before.items():
            continue  # 候选只是少了几项: 保留原值就是结论
        left.append(name)
    return left


async def settle_adopted(store: LineageStore, metadata: Metadata) -> None:
    conn = await store.connection()
    rows = await ao.current_rows(conn, RESULTS, {"metadata_id": metadata.id, "status": "differs"})
    if not rows:
        return
    row = dict(rows[0])
    changed = json.loads(row.get("changed_fields") or "[]")
    if not changed:
        return
    left = unadopted_fields(changed, unpack_detail(row.get("detail")).get("fields", {}), stored_values(metadata))
    new = {k: v for k, v in row.items() if k not in _ROW_META}
    new["note"] = f"采用后仍是原值: {'、'.join(left)}" if left else "已采用 (或保留原值: 候选没有多出内容)"
    new["status"] = "differs" if left else "same"
    new["changed_fields"] = json.dumps(left)
    await save_results(store, [new])
