"""(fork) 「删除弃置片的数据」在第一层的部分: 只删专属这部片的影片页观测与原始页面, 删前全部写进本机 jsonl 备份.

删什么: ``snapshots`` 里 ``subject_kind=movie`` 且 ``metadata_id`` 是这部片的, 或番号是它、``metadata_id`` 为空、库里又没有同号
别版本的; 这些快照的 ``snapshot_seen`` / ``page_fetches``; 这部片的 ``fetch_attempts``; 主体是它、网址别处不再引用的
``resource_fetches``; 原文库里不再被任何行引用的页面. 第二层还在引用的快照 (别的片用着)、演员页、清理记录都不删.
"""

from __future__ import annotations

import base64
import json
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any

from ..db import raw_archive
from .purge import delete_by_ids
from .store import FETCH_ATTEMPTS, PAGE_FETCHES, RESOURCE_FETCHES, SNAPSHOT_SEEN, SNAPSHOTS, decode_payload

if TYPE_CHECKING:
    from collections.abc import Collection, Sequence

    import aiosqlite

    from .store import SourcesStore


class BackupFailed(RuntimeError):
    """备份没写成: 什么也没删."""


def _marks(n: int) -> str:
    return ",".join("?" * n)


async def _select(conn: aiosqlite.Connection, sql: str, params: Sequence[Any]) -> list[dict[str, Any]]:
    async with conn.execute(sql, list(params)) as cur:
        names = [d[0] for d in cur.description]
        return [dict(zip(names, row, strict=True)) async for row in cur]


def _chunks[T](items: Sequence[T]) -> list[Sequence[T]]:
    return [items[i : i + 400] for i in range(0, len(items), 400)]


def _plain(row: dict[str, Any]) -> dict[str, Any]:
    out = dict(row)
    payload = out.get("payload")
    if isinstance(payload, bytes):
        try:
            out["payload"] = decode_payload(payload)
        except Exception:
            out["payload"] = {"base64": base64.b64encode(payload).decode()}
    return out


async def _referenced_outside(
    conn: aiosqlite.Connection,
    shas: Sequence[str],
    *,
    snapshots: Sequence[int],
    seen: Sequence[int],
    fetches: Sequence[int],
    attempts: Sequence[int],
) -> set[str]:
    """``shas`` 里仍被清单之外的行引用的那些 (``page_fetches`` / 快照 / seen / 失败尝试). 与保留期清理同一套来源,
    区别只在失败尝试也要按清单排除 (清理不删尝试, 这里删)."""
    params = {
        "c": json.dumps(list(shas)),
        "sn": json.dumps(list(snapshots)),
        "se": json.dumps(list(seen)),
        "pf": json.dumps(list(fetches)),
        "at": json.dumps(list(attempts)),
    }
    queries = [
        f"SELECT page_sha256 FROM {PAGE_FETCHES} WHERE page_sha256 IN (SELECT value FROM json_each(:c)) "
        "AND id NOT IN (SELECT value FROM json_each(:pf))"
    ]
    queries += [
        f"SELECT j.value FROM {table} s, json_each(s.page_shas) j WHERE s.page_shas IS NOT NULL "
        f"AND s.id NOT IN (SELECT value FROM json_each(:{doomed})) AND j.value IN (SELECT value FROM json_each(:c))"
        for table, doomed in ((SNAPSHOTS, "sn"), (SNAPSHOT_SEEN, "se"), (FETCH_ATTEMPTS, "at"))
    ]
    found: set[str] = set()
    for sql in queries:
        async with conn.execute(sql, params) as cur:
            found.update([str(r[0]) async for r in cur if r[0]])
    return found


async def delete_film_sources(
    store: SourcesStore,
    films: Sequence[tuple[int, str]],
    *,
    numbers_with_siblings: Collection[str],
    urls_still_used: Collection[str],
    lineage_shas: Collection[str],
) -> int:
    """删掉 ``films`` (``(id, 番号)``) 专属的第一层数据, 返回删掉的行数. 备份写不成抛 ``BackupFailed``."""
    if not films:
        return 0
    pages = store.pages
    conn = await store.connection()
    siblings = {n.upper() for n in numbers_with_siblings}
    async with store.write_lock:
        snapshots: dict[int, dict[str, Any]] = {}
        attempts: dict[int, dict[str, Any]] = {}
        resources: dict[int, dict[str, Any]] = {}
        for film_id, number in films:
            keys = [number, number.upper()]
            orphan_ok = number.upper() not in siblings
            for table, found in ((SNAPSHOTS, snapshots), (FETCH_ATTEMPTS, attempts), (RESOURCE_FETCHES, resources)):
                rows = await _select(
                    conn, f"SELECT * FROM {table} WHERE subject_kind = 'movie' AND metadata_id = ?", [film_id]
                )
                if orphan_ok:
                    rows += await _select(
                        conn,
                        f"SELECT * FROM {table} WHERE subject_kind = 'movie' AND subject_key IN (?, ?) "
                        "AND metadata_id IS NULL",
                        keys,
                    )
                found.update({int(r["id"]): r for r in rows})
        used_shas = set(lineage_shas)
        snapshots = {i: r for i, r in snapshots.items() if r["payload_sha256"] not in used_shas}
        resources = {i: r for i, r in resources.items() if r["url"] not in set(urls_still_used)}
        seen: list[dict[str, Any]] = []
        fetches: dict[int, dict[str, Any]] = {}
        for chunk in _chunks(list(snapshots)):
            seen += await _select(
                conn, f"SELECT * FROM {SNAPSHOT_SEEN} WHERE snapshot_id IN ({_marks(len(chunk))})", chunk
            )
        for column, ids in (
            ("snapshot_id", list(snapshots)),
            ("seen_id", [r["id"] for r in seen]),
            ("attempt_id", list(attempts)),
        ):
            for chunk in _chunks(ids):
                rows = await _select(
                    conn, f"SELECT * FROM {PAGE_FETCHES} WHERE {column} IN ({_marks(len(chunk))})", chunk
                )
                fetches.update({int(r["id"]): r for r in rows})

        shas: set[str] = {r["page_sha256"] for r in fetches.values() if r.get("page_sha256")}
        for row in (*snapshots.values(), *seen, *attempts.values()):
            shas.update(str(s) for s in json.loads(row.get("page_shas") or "[]"))
        orphan: list[str] = []
        if shas and pages is not None:
            kept = await _referenced_outside(
                conn,
                sorted(shas),
                snapshots=list(snapshots),
                seen=[r["id"] for r in seen],
                fetches=list(fetches),
                attempts=list(attempts),
            )
            orphan = sorted(shas - kept)

        now = datetime.now(UTC).isoformat()
        backup: list[dict[str, Any]] = [
            {"archived_at": now, "kind": f"discard_delete:{table}", "reason": "discard_delete", "row": _plain(row)}
            for table, rows in (
                (SNAPSHOTS, list(snapshots.values())),
                (SNAPSHOT_SEEN, seen),
                (PAGE_FETCHES, list(fetches.values())),
                (FETCH_ATTEMPTS, list(attempts.values())),
                (RESOURCE_FETCHES, list(resources.values())),
            )
            for row in rows
        ]
        if orphan and pages is not None:
            backup.extend(
                {
                    "archived_at": now,
                    "kind": "discard_delete:pages",
                    "reason": "discard_delete",
                    "row": {k: base64.b64encode(v).decode() if isinstance(v, bytes) else v for k, v in row.items()},
                }
                for row in await pages.stored_rows(orphan)
            )
        if not raw_archive.archive_rows(backup):
            raise BackupFailed("第一层备份写入失败, 第一层没有删任何数据")
        try:
            await delete_by_ids(
                conn,
                (
                    (PAGE_FETCHES, list(fetches)),
                    (SNAPSHOT_SEEN, [r["id"] for r in seen]),
                    (SNAPSHOTS, list(snapshots)),
                    (FETCH_ATTEMPTS, list(attempts)),
                    (RESOURCE_FETCHES, list(resources)),
                ),
            )
            await conn.commit()
        except BaseException:
            await conn.rollback()
            raise
        if orphan and pages is not None:
            await pages.delete(orphan)
    return len(backup)
