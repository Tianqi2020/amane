"""(fork, Q499) 来源库里没记归属的影片当前快照按番号一次补上 ``metadata_id``, 启动时做一遍.

首刮时条目还没建、早期版本与回填写下的行都没有归属; 以后同一番号拆出第二部片, 原片按归属就读不到它们.
只填空值、只写 ``metadata_id`` 这一列 (正文、页面、取代链都不动), 且只在番号确定是哪一部片时填, 所以补完每部片读到的快照不变.
拿不准的不填, 连原因记下来. 提交来源库之前先把要补的 (行 id, 影片 id) 写进归档 (``raw-snapshots-*.jsonl`` 里 ``snapshot_owner:v1`` 那一行), 写不成就不补, 下次启动再试;
做过一次记在第二层 ``lineage_repairs``.
"""

from __future__ import annotations

import asyncio
from collections import Counter
from collections.abc import Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING

import structlog

from ..db import raw_archive
from ..lineage import append_only as ao
from .backfill import read_archive_rows
from .store import SNAPSHOTS

if TYPE_CHECKING:
    from ..db.repository import Repository
    from ..lineage.store import LineageStore
    from .store import SourcesStore

logger = structlog.get_logger(__name__)

REPAIR_NAME = "snapshot_owner_v1"
FILL_KIND = "snapshot_owner:v1"  # (fork) 归档里补归属清单的 kind
NO_FILM = "no_film"
"""库里没有这个番号的条目."""
SIBLINGS = "siblings"
"""同号有两部及以上: 说不准是哪一部的."""
SPELLING = "spelling"
"""番号写法与条目不同 (读取时按番号认不到这一行), 填了会让这部片多读到它."""
HAS_OWN = "has_own"
"""本片在同一站同一页已经有自己名下的当前行."""


class ArchiveFailed(RuntimeError):
    """补归属清单写不进归档: 来源库没有改."""


@dataclass
class OwnerFill:
    filled: list[int] = field(default_factory=list)
    """补上归属的快照行 id."""
    sites: Counter[str] = field(default_factory=Counter)
    """站点键 -> 补了几行."""
    skipped: dict[str, Counter[str]] = field(default_factory=dict)
    """原因 -> {番号: 行数}."""


async def fill_unowned_owners(store: SourcesStore, films: Sequence[tuple[int, str]]) -> OwnerFill:
    """``films``: 库里全部影片条目的 ``(id, 番号)``. 重复跑只处理还空着的行."""
    by_number: dict[str, list[tuple[int, str]]] = {}
    for film_id, number in films:
        by_number.setdefault(number.upper(), []).append((film_id, number))
    out = OwnerFill()
    conn = await store.connection()
    async with store.write_lock:
        async with conn.execute(
            f"SELECT id, subject_key, site_key, detail_url, metadata_id FROM {SNAPSHOTS} "
            "WHERE subject_kind = 'movie' AND superseded_by IS NULL ORDER BY id"
        ) as cur:
            rows = await cur.fetchall()
        owned = {(key, site, url, mid) for _, key, site, url, mid in rows if mid is not None}
        updates: list[tuple[int, int]] = []
        for row_id, key, site, url, mid in rows:
            if mid is not None:
                continue
            matches = by_number.get(str(key).upper(), [])
            if not matches:
                reason = NO_FILM
            elif len(matches) > 1:
                reason = SIBLINGS
            elif key != matches[0][1]:  # 有的读取 (``movie_actor_credits``) 只按一字不差的番号认, 大小写不同的也不填
                reason = SPELLING
            elif (key, site, url, matches[0][0]) in owned:
                reason = HAS_OWN
            else:
                updates.append((matches[0][0], row_id))
                out.filled.append(row_id)
                out.sites[str(site)] += 1
                continue
            out.skipped.setdefault(reason, Counter())[str(key)] += 1
        if updates:
            backup = {
                "archived_at": ao.now_iso(),
                "kind": FILL_KIND,
                "reason": "snapshot_owner",
                "pairs": [[row_id, film_id] for film_id, row_id in updates],
            }
            if not await asyncio.to_thread(raw_archive.archive_rows, [backup]):
                raise ArchiveFailed("补归属清单写不进归档, 来源库没有改")
        try:
            await conn.executemany(
                f"UPDATE {SNAPSHOTS} SET metadata_id = ? WHERE id = ? AND metadata_id IS NULL", updates
            )
            await conn.commit()
        except BaseException:
            await conn.rollback()
            raise
    return out


async def revert_owner_fill(store: SourcesStore, archive_dir: Path, *, apply: bool = True) -> list[int]:
    """(fork, Q546) 按归档里最后一条补归属清单退回: 只清现值仍等于清单里片 id 的行, 返回这些行 id. ``apply`` 为假时只查不改.

    只看最后一条: 提交失败那次留下的清单没生效, 其后成功的那次另记了一条."""
    listed = await asyncio.to_thread(
        lambda: [row for _, _, row in read_archive_rows(archive_dir) if row.get("kind") == FILL_KIND]
    )
    if not listed:
        return []
    pairs = [(int(row_id), int(film_id)) for row_id, film_id in listed[-1]["pairs"]]
    conn = await store.connection()
    reverted: list[int] = []
    async with store.write_lock:
        try:
            for row_id, film_id in pairs:
                async with conn.execute(
                    f"UPDATE {SNAPSHOTS} SET metadata_id = NULL WHERE id = ? AND metadata_id = ? RETURNING id",
                    (row_id, film_id),
                ) as cur:
                    reverted.extend(int(found) for (found,) in await cur.fetchall())
            await (conn.commit() if apply else conn.rollback())
        except BaseException:
            await conn.rollback()
            raise
    return reverted


async def fill_snapshot_owners(repo: Repository, store: SourcesStore, lineage: LineageStore) -> OwnerFill | None:
    """启动时调 (须在任务执行器启动之前): 做过、或还没有来源库时返回 ``None``."""
    if not Path(store.path).is_file() or await lineage.repair_applied(REPAIR_NAME):
        return None
    out = await fill_unowned_owners(store, await repo.list_film_numbers())
    skipped = {reason: dict(numbers) for reason, numbers in sorted(out.skipped.items())}
    await lineage.record_repair(
        REPAIR_NAME, len(out.filled), {"filled": out.filled, "sites": dict(out.sites), "skipped": skipped}
    )
    logger.info(
        "sources snapshot owners filled",
        rows=len(out.filled),
        skipped={reason: sum(numbers.values()) for reason, numbers in out.skipped.items()},
    )
    return out
