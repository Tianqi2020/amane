"""(fork) 重新解析出的新快照同步进主库 ``raw`` 并记女优编号.

离线重算只比字段值: 快照里只多了编号的片判 ``same``、不会写库, 而按编号认人、拆人读的是主库 ``raw`` 与 ``actor_site_ids``.
直接拿现行的重新解析快照与 ``raw`` 比, 不看核对表的代码版本与状态 (下一版解析同一页会判「没变化」), 重复执行结果不变.
"""

from __future__ import annotations

import asyncio
from collections.abc import Mapping
from itertools import batched
from pathlib import Path
from typing import TYPE_CHECKING, Any

from ..aggregate.actor_site_ids import actor_site_id_entries
from ..db.raw_archive import strip_marks
from ..lineage import append_only as ao
from .store import REPARSE_SOURCE, SNAPSHOTS, decode_payload

if TYPE_CHECKING:
    from collections.abc import Collection, Sequence

    from ..db.repository import Repository
    from ..lineage.store import LineageStore
    from .store import SourcesStore

_BATCH = 200
_CURRENT = (
    f"SELECT id, metadata_id, subject_key FROM {SNAPSHOTS} WHERE +superseded_by IS NULL AND source = '{REPARSE_SOURCE}'"
)
_PROGRESS = "reparse_sync_runs"
_BACKFILL = "current-reparsed-raw"


def _marks(snapshot: Mapping[str, Any]) -> dict[str, Any]:
    return {key: value for key, value in snapshot.items() if key.startswith("_")}


async def sync_reparsed(repo: Repository, sources: SourcesStore, metadata_ids: Collection[int]) -> int:
    """这几部片现行的重新解析快照换进主库 ``raw`` (内部标记保留; ``raw`` 里没有这个站、或指向另一页的不动), 返回改了几部."""
    conn = await sources.connection()
    wanted = set(metadata_ids)
    found: list[tuple[int, int]] = []
    for chunk in batched(sorted(wanted), _BATCH, strict=False):
        marks = ",".join("?" * len(chunk))
        async with conn.execute(f"{_CURRENT} AND metadata_id IN ({marks})", list(chunk)) as cursor:
            found += [(int(row[0]), int(row[1])) for row in await cursor.fetchall()]
    by_key: dict[str, str] = {}
    for number in (await repo.get_metadata_numbers(wanted)).values():
        by_key[number] = by_key[number.upper()] = number
    early: list[tuple[int, str]] = []
    for chunk in batched(sorted(by_key), _BATCH, strict=False):
        marks = ",".join("?" * len(chunk))
        query = f"{_CURRENT} AND subject_kind = 'movie' AND subject_key IN ({marks}) AND metadata_id IS NULL"
        async with conn.execute(query, list(chunk)) as cursor:
            early += [(int(row[0]), by_key[str(row[2])]) for row in await cursor.fetchall()]
    found += [(snapshot, film) for snapshot, film in await _films_of(repo, early) if film in wanted]
    return len(await _apply(repo, conn, found))


async def sync_all_reparsed(repo: Repository, sources: SourcesStore, lineage: LineageStore) -> int:
    """全库现行的重新解析快照补进主库一次 (以前只同步当前代码版本判「有变化」的, 早期快照漏了). 不重算.

    按快照 id 分批, 每批记进度: 中断后接着做, 做完的不再扫."""
    if not Path(lineage.path).exists():  # 第二层从没建过就没解析过; 不为此建库
        return 0
    progress = await lineage.connection()
    await ao.ensure_table(progress, _PROGRESS, "name TEXT NOT NULL, last_id INTEGER NOT NULL, done INTEGER NOT NULL")
    rows = await ao.current_rows(progress, _PROGRESS, {"name": _BACKFILL})
    if any(row["done"] for row in rows):
        return 0
    after = max((int(row["last_id"]) for row in rows), default=0)
    conn = await sources.connection()
    changed: set[int] = set()  # 一部片几个站的快照常落在不同批, 按片去重 (Q493)
    while True:
        async with conn.execute(
            f"{_CURRENT} AND subject_kind = 'movie' AND id > ? ORDER BY id LIMIT {_BATCH}", [after]
        ) as cursor:
            batch = [(int(row[0]), row[1], str(row[2])) for row in await cursor.fetchall()]
        if batch:
            after = batch[-1][0]
            numbered = [(snapshot, int(film)) for snapshot, film, _ in batch if film is not None]
            early = await _films_of(repo, [(snapshot, key) for snapshot, film, key in batch if film is None])
            changed |= await _apply(repo, conn, [*numbered, *early])
        await ao.append_row(
            progress,
            _PROGRESS,
            {"name": _BACKFILL, "last_id": after, "done": int(not batch)},
            key={"name": _BACKFILL},
            source="reparse",
        )
        if not batch:
            return len(changed)
        await asyncio.sleep(0.05)  # 后台补数据, 让开写库的其它任务


async def _films_of(repo: Repository, early: Sequence[tuple[int, str]]) -> list[tuple[int, int]]:
    """早期快照没记影片编号: 按番号认, 只在这个番号只有一部片时认 (同离线重算读快照的口径). ``(快照 id, 番号)`` -> ``(快照 id, 影片 id)``."""
    films: dict[str, int | None] = {}
    out: list[tuple[int, int]] = []
    for snapshot, number in early:
        if number not in films:
            found = await repo.list_metadata_by_number(number)
            films[number] = found[0].id if len(found) == 1 else None
        if (film := films[number]) is not None:
            out.append((snapshot, film))
    return out


async def _apply(repo: Repository, conn: Any, found: Sequence[tuple[int, int]]) -> set[int]:
    """``(快照 id, 影片 id)``: 换进 ``raw`` 并记女优编号, 返回改了的影片 id. 相同的不写, 重复做结果不变."""
    todo: dict[int, list[int]] = {}
    for snapshot, film in found:
        todo.setdefault(film, []).append(snapshot)
    changed: set[int] = set()
    for chunk in batched(sorted(todo), _BATCH, strict=False):
        updates: dict[int, dict[str, dict[str, Any]]] = {}
        for metadata_id in chunk:
            for snapshot_id in sorted(todo[metadata_id]):
                async with conn.execute(
                    f"SELECT site_key, payload FROM {SNAPSHOTS} WHERE id = ?", [snapshot_id]
                ) as cursor:
                    row = await cursor.fetchone()
                if row is not None:
                    updates.setdefault(metadata_id, {})[str(row[0])] = decode_payload(row[1])
        for metadata_id, raw in (await repo.replace_raw_snapshots(updates, _merge)).items():
            changed.add(metadata_id)
            entries = actor_site_id_entries(raw, await repo.get_film_cast_names(metadata_id))
            if entries:
                await repo.record_actor_site_ids(entries)
    return changed


def _merge(current: Mapping[str, Any], new: Mapping[str, Any]) -> dict[str, Any] | None:
    """一个站的 ``raw`` 快照换成重新解析的内容; 指向另一页或内容没变时返回 ``None``."""
    old_url, new_url = current.get("source_url"), new.get("source_url")
    if old_url and new_url and old_url != new_url:
        return None
    merged = {**new, **_marks(current)}
    return None if strip_marks(merged) == strip_marks(current) else merged
