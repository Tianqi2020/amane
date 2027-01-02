"""(fork) 「删除弃置片的数据」在第一层的部分: 只删专属这部片的影片页观测与原始页面, 删前全部写进本机 jsonl 备份.

删什么: ``snapshots`` 里 ``subject_kind=movie`` 且 ``metadata_id`` 是这部片的, 或番号是它、``metadata_id`` 为空、库里又没有同号
别版本的; 这些快照的 ``snapshot_seen`` / ``page_fetches``; 这部片的 ``fetch_attempts``; 主体是它、网址别处不再引用的
``resource_fetches``; 原文库里不再被任何行引用的页面. 第二层还在引用的快照 (别的片用着)、演员页、清理记录都不删.
留下的行里 ``superseded_by`` 指着被删快照的, 删时一并接好 (``_plan_relink``), 不留指向不存在行的链.
"""

from __future__ import annotations

import asyncio
import base64
import json
from collections.abc import Awaitable, Callable, Collection, Mapping, Sequence
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any

import structlog

from ..db import raw_archive
from ..media.resource_store import RESOURCE_URL_PREFIX, ResourceStore
from .purge import delete_by_ids
from .store import FETCH_ATTEMPTS, PAGE_FETCHES, RESOURCE_FETCHES, SNAPSHOT_SEEN, SNAPSHOTS, decode_payload

if TYPE_CHECKING:
    from collections.abc import Collection, Mapping, Sequence

    import aiosqlite

    from .store import SourcesStore

logger = structlog.get_logger(__name__)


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
    区别在失败尝试的 ``page_shas``: 这里照算引用 (按清单排除要删的尝试); 保留期清理不删尝试, 只认页面记录."""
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


def _aware(text: str) -> datetime:
    value = datetime.fromisoformat(text)
    return value if value.tzinfo is not None else value.replace(tzinfo=UTC)


def _not_after(row: dict[str, Any], before: Mapping[int, str], film_id: int) -> bool:
    cutoff = before.get(film_id)
    if cutoff is None:
        return True
    try:
        return _aware(str(row["created_at"])) < _aware(cutoff)
    except ValueError:
        return False  # 时间读不出来: 不删


async def _plan_relink(
    conn: aiosqlite.Connection,
    doomed: Mapping[int, Mapping[str, Any]],
    owners: Mapping[str, int],
    alive: Collection[int],
) -> list[dict[str, Any]]:
    """删快照前算好取代链怎么接 (只读): 每个指着被删行的留下行一项 ``{id, from_by, from_at, to_by}``.

    沿链找到第一个还在的行就改指它. 链一直到底都被删了的: 同键同归属另有当前行就指它; 归属是一部还在库里的片 (``alive``),
    而链尾是别的片的行 (当初不该被它取代), 就改回当前行 (``to_by`` 为空); 其余 (没归属、归属的片这次也删、与链尾同归属)
    记 0 (被取代为空): 宁可读不到, 不让别的片按番号读到它. ``owners``: 没记归属的行按番号算给哪部片 (只含没有同号别版本的番号).
    """
    groups: dict[tuple[str, str, str], list[int]] = {}
    for row_id, row in doomed.items():
        groups.setdefault((row["subject_kind"], row["subject_key"], row["site_key"]), []).append(row_id)
    columns = "id, subject_kind, subject_key, metadata_id, site_key, detail_url, superseded_by, superseded_at"
    stale: list[dict[str, Any]] = []
    for group, ids in groups.items():  # 按键的索引前缀查: ``superseded_by`` 没有索引, 直接筛它要扫全表
        for chunk in _chunks(ids):
            sql = (
                f"SELECT {columns} FROM {SNAPSHOTS} WHERE subject_kind = ? AND subject_key = ? AND site_key = ? "
                f"AND superseded_by IN ({_marks(len(chunk))})"
            )
            stale += [r for r in await _select(conn, sql, [*group, *chunk]) if int(r["id"]) not in doomed]

    def owner(row: Mapping[str, Any]) -> int | None:
        if row["metadata_id"] is not None or row["subject_kind"] != "movie":
            return row["metadata_id"]
        return owners.get(str(row["subject_key"]))

    links: list[dict[str, Any]] = []
    revived: dict[tuple[Any, ...], int] = {}
    for row in sorted(stale, key=lambda r: int(r["id"]), reverse=True):  # 新的先定, 同一归属只复活一行
        target: int | None = int(row["superseded_by"])
        last: Mapping[str, Any] = row
        visited: set[int] = set()
        while target is not None and target in doomed:
            if target in visited:
                logger.warning("sources snapshot chain loops", snapshot=row["id"])
                target = 0
                break
            visited.add(target)
            last = doomed[target]
            target = None if last["superseded_by"] is None else int(last["superseded_by"])
        if target is None:
            key = (row["subject_kind"], row["subject_key"], row["site_key"], row["detail_url"])
            sql = (
                f"SELECT {columns} FROM {SNAPSHOTS} WHERE subject_kind = ? AND subject_key = ? AND site_key = ? "
                "AND detail_url IS ? AND +superseded_by IS NULL ORDER BY id"
            )
            live = [r for r in await _select(conn, sql, key) if int(r["id"]) not in doomed and owner(r) == owner(row)]
            slot = (*key, owner(row))
            if live:
                target = int(live[-1]["id"])
            elif slot in revived:
                target = revived[slot]
            elif owner(row) in alive and owner(row) != owner(last):
                revived[slot] = int(row["id"])
            else:
                target = 0
        links.append(
            {"id": row["id"], "from_by": row["superseded_by"], "from_at": row["superseded_at"], "to_by": target}
        )
    return links


async def _apply_relink(conn: aiosqlite.Connection, links: Sequence[Mapping[str, Any]]) -> None:
    """(不提交) 现值还是算的时候那个才改."""
    for link in links:
        await conn.execute(
            f"UPDATE {SNAPSHOTS} SET superseded_by = ?, superseded_at = ? WHERE id = ? AND superseded_by = ?",
            [link["to_by"], None if link["to_by"] is None else link["from_at"], link["id"], link["from_by"]],
        )


async def delete_film_sources(
    store: SourcesStore,
    films: Sequence[tuple[int, str]],
    *,
    numbers_with_siblings: Collection[str],
    urls_still_used: Collection[str],
    lineage_shas: Collection[str],
    before: Mapping[int, str] | None = None,
    keep: Callable[[list[tuple[str, dict[str, list[dict[str, Any]]]]]], Awaitable[None]] | None = None,
    films_alive: Collection[int] = (),
) -> int:
    """删掉 ``films`` (``(id, 番号)``) 专属的第一层数据, 返回删掉的行数. 备份写不成抛 ``BackupFailed``.

    ``before``: 启动补做时同号又有片了, 这些影片只删该时间之前写的行.
    ``films_alive``: 库里还在的同号片 id; 只有它们的行会在接链时改回当前行 (见 ``_plan_relink``).
    """
    if not films:
        return 0
    pages = store.pages
    conn = await store.connection()
    siblings = {n.upper() for n in numbers_with_siblings}
    used = set(urls_still_used)
    cutoffs = before or {}
    ids = [film_id for film_id, _number in films]
    alive = set(films_alive) - set(ids)
    owners = {key: film_id for film_id, n in films if n.upper() not in siblings for key in (n, n.upper())}
    # (fork, Q464) 读、备份、删全在写锁内: 同号别的片这期间再写会给要删的快照挂上新行, 锁外读到的编号漏删它.
    async with store.write_lock:
        found: dict[str, dict[int, dict[str, Any]]] = {}
        for table in (SNAPSHOTS, FETCH_ATTEMPTS, RESOURCE_FETCHES):
            mine: dict[int, dict[str, Any]] = {}
            for chunk in _chunks(ids):
                sql = f"SELECT * FROM {table} WHERE subject_kind = 'movie' AND metadata_id IN ({_marks(len(chunk))})"
                for row in await _select(conn, sql, chunk):
                    if _not_after(row, cutoffs, int(row["metadata_id"])):
                        mine[int(row["id"])] = row
            for chunk in _chunks(sorted(owners)):
                sql = (
                    f"SELECT * FROM {table} WHERE subject_kind = 'movie' AND metadata_id IS NULL "
                    f"AND subject_key IN ({_marks(len(chunk))})"
                )
                for row in await _select(conn, sql, chunk):
                    if _not_after(row, cutoffs, owners[str(row["subject_key"])]):
                        mine[int(row["id"])] = row
            found[table] = mine
        used_shas = set(lineage_shas)
        snapshots = {i: r for i, r in found[SNAPSHOTS].items() if r["payload_sha256"] not in used_shas}
        attempts = found[FETCH_ATTEMPTS]
        resources = {
            i: r
            for i, r in found[RESOURCE_FETCHES].items()
            if r["url"] not in used and f"{RESOURCE_URL_PREFIX}/{ResourceStore.url_hash(str(r['url']))}" not in used
        }
        seen: list[dict[str, Any]] = []
        fetches: dict[int, dict[str, Any]] = {}
        for chunk in _chunks(list(snapshots)):
            seen += await _select(
                conn, f"SELECT * FROM {SNAPSHOT_SEEN} WHERE snapshot_id IN ({_marks(len(chunk))})", chunk
            )
        for column, owned in (
            ("snapshot_id", list(snapshots)),
            ("seen_id", [r["id"] for r in seen]),
            ("attempt_id", list(attempts)),
        ):
            for chunk in _chunks(owned):
                rows = await _select(
                    conn, f"SELECT * FROM {PAGE_FETCHES} WHERE {column} IN ({_marks(len(chunk))})", chunk
                )
                fetches.update({int(r["id"]): r for r in rows})

        shas: set[str] = {r["page_sha256"] for r in fetches.values() if r.get("page_sha256")}
        for row in (*snapshots.values(), *seen, *attempts.values()):
            shas.update(str(s) for s in json.loads(row.get("page_shas") or "[]"))

        async def orphaned() -> list[str]:
            if not shas or pages is None:
                return []
            referenced = await _referenced_outside(
                conn,
                sorted(shas),
                snapshots=list(snapshots),
                seen=[r["id"] for r in seen],
                fetches=list(fetches),
                attempts=list(attempts),
            )
            return sorted(shas - referenced)

        orphan = await orphaned()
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
        if not await asyncio.to_thread(raw_archive.archive_rows, backup):
            raise BackupFailed("第一层备份写入失败, 第一层没有删任何数据")
        if keep is not None and backup:  # (fork) 修改记录: 原样行与所在的库, 删之前记
            undo_tables = {
                SNAPSHOTS: list(snapshots.values()),
                SNAPSHOT_SEEN: seen,
                PAGE_FETCHES: list(fetches.values()),
                FETCH_ATTEMPTS: list(attempts.values()),
                RESOURCE_FETCHES: list(resources.values()),
            }
            if links := await _plan_relink(conn, snapshots, owners, alive):
                undo_tables["snapshot_links"] = links  # 不是表: 撤销时按它把指针改回 (``undo.discard``)
            undo_rows = [(store.path, {table: rows for table, rows in undo_tables.items() if rows})]
            if orphan and pages is not None:
                undo_rows.append((pages.path, {"pages": await pages.stored_rows(orphan)}))
            await keep(undo_rows)
        try:
            links = await _plan_relink(conn, snapshots, owners, alive)
            await _apply_relink(conn, links)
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
        if links:
            logger.info("sources snapshot chain relinked", rows=len(links))
        if orphan and pages is not None:  # 备份期间又被别处引用的不删
            await pages.delete(sorted(set(orphan) & set(await orphaned())))
    return len(backup)
