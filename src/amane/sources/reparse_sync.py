"""(fork) 重新解析出的新快照同步进主库 ``raw`` 并记女优编号.

离线重算只比字段值: 快照里只多了编号的片判 ``same``、不会写库, 而按编号认人、拆人读的是主库 ``raw`` 与 ``actor_site_ids``.
按 ``reparse_checks`` 做 (中断后续做不漏), 重复执行结果不变.
"""

from __future__ import annotations

from collections.abc import Mapping
from itertools import batched
from typing import TYPE_CHECKING, Any

from ..aggregate.actor_site_ids import actor_site_id_entries
from ..build_info import code_version
from ..db.raw_archive import strip_marks
from ..lineage import append_only as ao
from .reparse import CHECK_COLUMNS, CHECK_INDEXES, CHECKS
from .store import SNAPSHOTS, decode_payload

if TYPE_CHECKING:
    from collections.abc import Collection

    from ..db.repository import Repository
    from ..lineage.store import LineageStore
    from .store import SourcesStore

_BATCH = 200


def _marks(snapshot: Mapping[str, Any]) -> dict[str, Any]:
    return {key: value for key, value in snapshot.items() if key.startswith("_")}


async def sync_reparsed(
    repo: Repository, sources: SourcesStore, lineage: LineageStore, metadata_ids: Collection[int]
) -> int:
    """这个代码版本下重新解析有变化的快照换进主库 ``raw`` (内部标记保留; ``raw`` 里没有这个站、或指向另一页的不动), 返回改了几部."""
    checks = await lineage.connection()
    await ao.ensure_table(checks, CHECKS, CHECK_COLUMNS, indexes=CHECK_INDEXES)
    async with checks.execute(
        f"SELECT metadata_id, snapshot_id FROM {CHECKS} WHERE superseded_by IS NULL AND code_version = ? "
        "AND status IN ('updated', 'rejected')",
        [code_version()],
    ) as cursor:
        rows = [(row[0], int(row[1])) for row in await cursor.fetchall()]
    wanted = set(metadata_ids)
    conn = await sources.connection()
    todo: dict[int, list[int]] = {}
    early: set[int] = set()
    for metadata_id, snapshot_id in rows:
        if metadata_id is None:
            early.add(snapshot_id)
        elif metadata_id in wanted:
            todo.setdefault(int(metadata_id), []).append(snapshot_id)
    if early:
        for snapshot_id, film in (await _early_snapshots(repo, conn, wanted, early)).items():
            todo.setdefault(film, []).append(snapshot_id)
    changed = 0
    for chunk in batched(sorted(todo), _BATCH, strict=False):
        updates: dict[int, dict[str, dict[str, Any]]] = {}
        for metadata_id in chunk:
            for snapshot_id in todo[metadata_id]:
                async with conn.execute(
                    f"SELECT site_key, payload FROM {SNAPSHOTS} WHERE id = ? AND superseded_by IS NULL", [snapshot_id]
                ) as cursor:
                    found = await cursor.fetchone()
                if found is not None:
                    updates.setdefault(metadata_id, {})[str(found[0])] = decode_payload(found[1])
        for metadata_id, raw in (await repo.replace_raw_snapshots(updates, _merge)).items():
            changed += 1
            entries = actor_site_id_entries(raw, await repo.get_film_cast_names(metadata_id))
            if entries:
                await repo.record_actor_site_ids(entries)
    return changed


async def _early_snapshots(repo: Repository, conn: Any, wanted: set[int], snapshot_ids: set[int]) -> dict[int, int]:
    """早期快照没记影片编号: 按番号认, 只在这个番号只有一部片时认 (同离线重算读快照的口径). 返回 {快照 id: 影片 id}.

    本函数按批被反复调用, 早期行很多: 从 ``wanted`` 这几部的番号去找它们的早期行, 不相干的行不查."""
    by_key: dict[str, str] = {}
    for number in (await repo.get_metadata_numbers(wanted)).values():
        by_key[number] = by_key[number.upper()] = number
    matched: dict[str, list[int]] = {}
    for chunk in batched(sorted(by_key), _BATCH, strict=False):
        marks = ",".join("?" * len(chunk))
        async with conn.execute(
            f"SELECT id, subject_key FROM {SNAPSHOTS} WHERE subject_kind = 'movie' AND subject_key IN ({marks}) "
            "AND metadata_id IS NULL AND superseded_by IS NULL",
            list(chunk),
        ) as cursor:
            for snapshot_id, key in await cursor.fetchall():
                if int(snapshot_id) in snapshot_ids:
                    matched.setdefault(by_key[str(key)], []).append(int(snapshot_id))
    out: dict[int, int] = {}
    for number, ids in matched.items():
        films = await repo.list_metadata_by_number(number)
        if len(films) == 1 and films[0].id in wanted:
            out.update(dict.fromkeys(ids, films[0].id))
    return out


def _merge(current: Mapping[str, Any], new: Mapping[str, Any]) -> dict[str, Any] | None:
    """一个站的 ``raw`` 快照换成重新解析的内容; 指向另一页或内容没变时返回 ``None``."""
    old_url, new_url = current.get("source_url"), new.get("source_url")
    if old_url and new_url and old_url != new_url:
        return None
    merged = {**new, **_marks(current)}
    return None if strip_marks(merged) == strip_marks(current) else merged
