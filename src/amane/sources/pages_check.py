"""页面原文对账 (只读): ``page_fetches`` / ``snapshots`` 里记着的页面哈希, 在详情页原文库里是不是真有正文.

``seen`` 行内容没变时只记哈希、不存正文 (``_store_pages(keep_body=False)``), 同一份内容早先的正文已经在库里: 这是设计如此,
``page_fetches.body_stored`` 区分「已存正文」与「只有哈希」. 六类结果:

- ``hash_only_unchanged``: ``seen`` 行只有哈希 (原文库里没有这个哈希), 且同一快照有存过正文的页 -> 正常;
- ``hash_only_orphan``: 只有哈希, 同一快照一份正文都没有 -> 可以补抓;
- ``lost``: 声称存了 (``body_stored = 1``, 或快照 / seen / 尝试的 ``page_shas`` 列出) 的哈希, 原文库里却没有 -> 真丢失, 应为 0;
- ``snapshot_no_page_backfill``: 当前影片快照没有任何页面, 且是回填行 (``time_basis`` 不是 ``observed``);
- ``snapshot_no_page_observed``: 当前影片快照没有任何页面, 且是实时观测 -> 爬虫漏洞;
- ``actor_snapshot_no_page``: 当前演员快照没有任何页面, 且它的来源声明要存页面 (``ACTOR_PAGE_SITES``). 其它演员来源按设计不存页面, 不算缺口.

r18dev (镜像库页) 与旧 NFO (文件页) 的快照不在「没有页面」之列单独算 (它们各有自己的来源页, 由别的回填补).
"""

from __future__ import annotations

import json
from collections import OrderedDict
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Final

import aiosqlite

from .safeopen import sqlite_uri
from .store import FETCH_ATTEMPTS, PAGE_FETCHES, SNAPSHOT_SEEN, SNAPSHOTS

if TYPE_CHECKING:
    from collections.abc import Callable, Sequence

    from .store import SourcesStore

HASH_ONLY_UNCHANGED: Final = "hash_only_unchanged"
HASH_ONLY_ORPHAN: Final = "hash_only_orphan"
LOST: Final = "lost"
SNAPSHOT_NO_PAGE_BACKFILL: Final = "snapshot_no_page_backfill"
SNAPSHOT_NO_PAGE_OBSERVED: Final = "snapshot_no_page_observed"
ACTOR_SNAPSHOT_NO_PAGE: Final = "actor_snapshot_no_page"
CATEGORIES: Final = (
    HASH_ONLY_UNCHANGED,
    HASH_ONLY_ORPHAN,
    LOST,
    SNAPSHOT_NO_PAGE_BACKFILL,
    SNAPSHOT_NO_PAGE_OBSERVED,
    ACTOR_SNAPSHOT_NO_PAGE,
)
ACTOR_PAGE_SITES: Final = ("minnano",)
"""会存演员页原文的演员来源 (有详情阶段截取, 见 ``handlers/actor_scrape.py``)."""
NO_PAGE_SKIPPED_SITES: Final = ("r18dev", "local_nfo")
RESCRAPABLE: Final = (HASH_ONLY_ORPHAN, LOST, SNAPSHOT_NO_PAGE_BACKFILL, SNAPSHOT_NO_PAGE_OBSERVED)
"""可以按站补抓的类别 (``hash_only_unchanged`` 正常, 不用补)."""
_BATCH = 500


@dataclass(frozen=True, slots=True)
class PageCheckItem:
    category: str
    site_key: str
    subject_kind: str
    subject_key: str
    snapshot_id: int | None
    metadata_id: int | None
    page_sha256: str | None = None
    url: str | None = None


@dataclass(slots=True)
class PagesCheckReport:
    counts: dict[str, dict[str, int]] = field(default_factory=lambda: {c: {} for c in CATEGORIES})
    """类别 -> 站点键 -> 数量."""
    items: list[PageCheckItem] = field(default_factory=list)
    """按 ``limit`` / ``offset`` / 过滤条件取出的明细."""
    pages_without_store: bool = False
    """没接原文库 (无法核对正文有无)."""

    def add(self, item: PageCheckItem, *, keep: bool) -> None:
        by_site = self.counts[item.category]
        by_site[item.site_key] = by_site.get(item.site_key, 0) + 1
        if keep:
            self.items.append(item)

    def totals(self) -> dict[str, int]:
        return {category: sum(by_site.values()) for category, by_site in self.counts.items()}


def _shas(raw: str | None) -> list[str]:
    if not raw:
        return []
    try:
        value = json.loads(raw)
    except ValueError:
        return []
    return [s for s in value if isinstance(s, str) and s] if isinstance(value, list) else []


async def _stored(store: SourcesStore, shas: Sequence[str]) -> set[str]:
    pages = store.pages
    out: set[str] = set()
    unique = sorted(set(shas))
    assert pages is not None
    for start in range(0, len(unique), _BATCH):
        out.update(await pages.stored_sizes(unique[start : start + _BATCH]))
    return out


async def check_pages(
    store: SourcesStore,
    *,
    category: str | None = None,
    site: str | None = None,
    limit: int | None = 500,
    offset: int = 0,
) -> PagesCheckReport:
    """全量核对一遍; ``category`` / ``site`` 过滤明细 (计数始终是全量); ``limit`` / ``offset`` 取明细的一页 (``limit=None`` 取全部).
    用单开的只读连接 (``mode=ro``) 读来源库, 长时间扫表不占写连接, 也不可能改数据; 库文件还不存在时当没有数据."""
    report = PagesCheckReport()
    if store.pages is None:
        report.pages_without_store = True
        return report
    path = Path(store.path)
    if not path.is_file():
        return report
    async with aiosqlite.connect(sqlite_uri(path, "ro"), uri=True) as conn:
        await _check_with(conn, store, report, category=category, site=site, limit=limit, offset=offset)
    return report


_REPORT_CACHE_MAX = 2  # (fork) ``_reports`` 是进程级缓存, 只留最近几份
_reports: OrderedDict[int, PagesCheckReport] = OrderedDict()


def remember_report(task_id: int, report: PagesCheckReport) -> None:
    """记下一次核对任务的完整结果 (明细翻页不重跑); 只留最近几次."""
    _reports[task_id] = report
    _reports.move_to_end(task_id)
    while len(_reports) > _REPORT_CACHE_MAX:
        _reports.popitem(last=False)


def cached_report(task_id: int) -> PagesCheckReport | None:
    return _reports.get(task_id)


async def _check_with(
    conn: aiosqlite.Connection,
    store: SourcesStore,
    report: PagesCheckReport,
    *,
    category: str | None,
    site: str | None,
    limit: int | None,
    offset: int,
) -> None:
    seen_so_far = 0

    def keep(item: PageCheckItem) -> bool:
        nonlocal seen_so_far
        if (category is not None and item.category != category) or (site is not None and item.site_key != site):
            return False
        seen_so_far += 1
        return seen_so_far > offset and (limit is None or seen_so_far <= offset + limit)

    await _check_hash_only(conn, store, report, keep)
    await _check_lost(conn, store, report, keep)
    await _check_no_page(conn, report, keep)


# 页面行归属: 快照自己的页 / seen 行的页 (归到它看到的那份快照) / 失败尝试的页 (没有快照)
_PAGE_OWNER_QUERY = (
    f"SELECT p.page_sha256, p.url, COALESCE(p.snapshot_id, e.snapshot_id), "
    "COALESCE(s.site_key, a.site_key), COALESCE(s.subject_kind, a.subject_kind), "
    "COALESCE(s.subject_key, a.subject_key), COALESCE(s.metadata_id, a.metadata_id) "
    f"FROM {PAGE_FETCHES} p LEFT JOIN {SNAPSHOT_SEEN} e ON e.id = p.seen_id "
    f"LEFT JOIN {SNAPSHOTS} s ON s.id = COALESCE(p.snapshot_id, e.snapshot_id) "
    f"LEFT JOIN {FETCH_ATTEMPTS} a ON a.id = p.attempt_id WHERE p.page_sha256 IS NOT NULL AND "
)


async def _check_hash_only(
    conn: aiosqlite.Connection,
    store: SourcesStore,
    report: PagesCheckReport,
    keep: Callable[[PageCheckItem], bool],
) -> None:
    # 1. 只有哈希的页面 (没声称存了正文): 原文库里也没有这个哈希的才算「只有哈希」
    async with conn.execute(_PAGE_OWNER_QUERY + "(p.body_stored IS NULL OR p.body_stored = 0)") as cur:
        hash_only = [r for r in await cur.fetchall() if r[3] is not None]
    in_store = await _stored(store, [r[0] for r in hash_only])
    snapshot_ids = sorted({int(r[2]) for r in hash_only if r[0] not in in_store and r[2] is not None})
    snapshots_with_body: set[int] = set()
    for start in range(0, len(snapshot_ids), _BATCH):
        chunk = snapshot_ids[start : start + _BATCH]
        async with conn.execute(
            f"SELECT COALESCE(p.snapshot_id, e.snapshot_id), p.page_sha256 FROM {PAGE_FETCHES} p "
            f"LEFT JOIN {SNAPSHOT_SEEN} e ON e.id = p.seen_id WHERE p.page_sha256 IS NOT NULL "
            f"AND COALESCE(p.snapshot_id, e.snapshot_id) IN ({','.join('?' * len(chunk))})",
            chunk,
        ) as cur:
            own = await cur.fetchall()
        stored_own = await _stored(store, [r[1] for r in own])
        snapshots_with_body.update(int(r[0]) for r in own if r[1] in stored_own)
    for sha, url, snapshot_id, site_key, kind, subject, metadata_id in hash_only:
        if sha in in_store:
            continue
        which = (
            HASH_ONLY_UNCHANGED
            if snapshot_id is not None and int(snapshot_id) in snapshots_with_body
            else HASH_ONLY_ORPHAN
        )
        item = PageCheckItem(
            which, site_key, kind, subject, None if snapshot_id is None else int(snapshot_id), metadata_id, sha, url
        )
        report.add(item, keep=keep(item))


async def _check_lost(
    conn: aiosqlite.Connection,
    store: SourcesStore,
    report: PagesCheckReport,
    keep: Callable[[PageCheckItem], bool],
) -> None:
    # 2. 声称存了正文却不在原文库里: 页面行 body_stored=1, 以及快照 / seen / 尝试的 page_shas
    claims: list[tuple[str, PageCheckItem]] = []
    async with conn.execute(_PAGE_OWNER_QUERY + "p.body_stored = 1") as cur:
        for sha, url, snapshot_id, site_key, kind, subject, metadata_id in await cur.fetchall():
            if site_key is not None:
                sid = None if snapshot_id is None else int(snapshot_id)
                claims.append((sha, PageCheckItem(LOST, site_key, kind, subject, sid, metadata_id, sha, url)))
    async with conn.execute(
        f"SELECT id, page_shas, site_key, subject_kind, subject_key, metadata_id FROM {SNAPSHOTS} WHERE page_shas IS NOT NULL AND page_shas <> ''"
    ) as cur:
        for snapshot_id, raw, site_key, kind, subject, metadata_id in await cur.fetchall():
            claims.extend(
                (sha, PageCheckItem(LOST, site_key, kind, subject, int(snapshot_id), metadata_id, sha))
                for sha in _shas(raw)
            )
    async with conn.execute(
        f"SELECT e.snapshot_id, e.page_shas, s.site_key, s.subject_kind, s.subject_key, s.metadata_id "
        f"FROM {SNAPSHOT_SEEN} e JOIN {SNAPSHOTS} s ON s.id = e.snapshot_id WHERE e.page_shas IS NOT NULL AND e.page_shas <> ''"
    ) as cur:
        for snapshot_id, raw, site_key, kind, subject, metadata_id in await cur.fetchall():
            claims.extend(
                (sha, PageCheckItem(LOST, site_key, kind, subject, int(snapshot_id), metadata_id, sha))
                for sha in _shas(raw)
            )
    async with conn.execute(
        # (fork) 只认仍有页面记录的哈希: 旧的「搜不到」搜索页清掉后尝试行不改, 页面记录没了就不算声称存着
        f"SELECT a.page_shas, a.site_key, a.subject_kind, a.subject_key, a.metadata_id, "
        f"(SELECT json_group_array(p.page_sha256) FROM {PAGE_FETCHES} p WHERE p.attempt_id = a.id) "
        f"FROM {FETCH_ATTEMPTS} a WHERE a.page_shas IS NOT NULL AND a.page_shas <> ''"
    ) as cur:
        for raw, site_key, kind, subject, metadata_id, recorded in await cur.fetchall():
            kept = set(_shas(recorded))
            claims.extend(
                (sha, PageCheckItem(LOST, site_key, kind, subject, None, metadata_id, sha))
                for sha in _shas(raw)
                if sha in kept
            )
    present = await _stored(store, [sha for sha, _ in claims])
    reported: set[tuple[str, str, int | None, str]] = set()
    for sha, item in claims:
        key = (item.site_key, item.subject_key, item.snapshot_id, sha)
        if sha in present or key in reported:
            continue
        reported.add(key)
        report.add(item, keep=keep(item))


async def _check_no_page(
    conn: aiosqlite.Connection, report: PagesCheckReport, keep: Callable[[PageCheckItem], bool]
) -> None:
    # 3. 当前快照一个页面都没有 (r18dev 与旧 NFO 另有来源页, 不在此列)
    skipped = " AND ".join(f"s.site_key NOT LIKE '{name}%'" for name in NO_PAGE_SKIPPED_SITES)
    async with conn.execute(
        f"SELECT s.id, s.site_key, s.subject_kind, s.subject_key, s.metadata_id, s.time_basis FROM {SNAPSHOTS} s "
        f"WHERE s.superseded_by IS NULL AND {skipped} "
        f"AND NOT EXISTS (SELECT 1 FROM {PAGE_FETCHES} p WHERE p.snapshot_id = s.id) "
        f"AND NOT EXISTS (SELECT 1 FROM {PAGE_FETCHES} p JOIN {SNAPSHOT_SEEN} e ON e.id = p.seen_id WHERE e.snapshot_id = s.id)"
    ) as cur:
        for snapshot_id, site_key, kind, subject, metadata_id, basis in await cur.fetchall():
            if kind == "actor":  # 演员与影片分开计
                if site_key.split(":", 1)[0] not in ACTOR_PAGE_SITES:
                    continue
                which = ACTOR_SNAPSHOT_NO_PAGE
            else:
                which = SNAPSHOT_NO_PAGE_OBSERVED if basis == "observed" else SNAPSHOT_NO_PAGE_BACKFILL
            item = PageCheckItem(which, site_key, kind, subject, int(snapshot_id), metadata_id)
            report.add(item, keep=keep(item))
