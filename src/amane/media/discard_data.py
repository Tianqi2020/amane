"""(fork) 弃置片在项目数据目录里的文件: 缓存的封面、海报、剧照、预告片与超分成品.

规则 (用户 12-21 批准, 弃置片的数据分离): 弃置时把这部片在数据目录里的文件挪进数据目录下的 ``discarded/``, 保持原来的相对结构,
数据库里记录这些文件路径的字段一起改 (见 ``ResourceStore.relocate``); 取消弃置时挪回原处. 存量在启动时迁移一次, 可重复跑.

哪些文件算这部片的: 它的 ``poster_urls`` / ``thumb_urls`` / ``trailer_urls`` / ``extrafanart_urls`` 引用的资源 (含内部 ``/api/resources/{hash}``
形式的裁剪海报、下架片剧照的存档键), 由资源表按引用解析, 不写死目录. **别的没弃置的片或演员也在引用的资源不挪**
(同号的另一个版本常共用同一张封面), 它们留在原处, 报告里计入 ``shared``.
NAS / 115 上的文件一概不碰, 这里只动数据目录.
"""

from __future__ import annotations

import asyncio
import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Protocol

import structlog

from .archive_still import archive_refs
from .resource_store import (
    DISCARDED_DIRNAME,
    RESOURCE_URL_PREFIX,
    ResourceStore,
    _url_hash,
    is_discarded_rel,
)

if TYPE_CHECKING:
    from collections.abc import Iterable

    from ..db.models import Metadata, Resource
    from ..db.repository import Repository
    from ..lineage.store import LineageStore

logger = structlog.get_logger()

_PAGE = 500


@dataclass(slots=True)
class MoveReport:
    """一次挪动的结果. ``moved`` 弃置时挪进去的资源数; ``restored`` 挪回原处的资源数; ``shared`` 因别的片也在用而留在原处的资源数."""

    moved: int = 0
    restored: int = 0
    shared: int = 0
    films: int = 0
    failed: int = 0

    def add(self, other: MoveReport) -> None:
        self.moved += other.moved
        self.restored += other.restored
        self.shared += other.shared
        self.failed += other.failed


class HasResourceRefs(Protocol):
    """带着资源引用的影片 (``Metadata`` 或删除前的快照 ``DeletedFilm``)."""

    @property
    def poster_urls(self) -> list[str]: ...
    @property
    def thumb_urls(self) -> list[str]: ...
    @property
    def trailer_urls(self) -> list[str]: ...
    @property
    def extrafanart_urls(self) -> dict[str, list[str]]: ...


def film_resource_refs(meta: HasResourceRefs) -> list[str]:
    """这部片引用的全部资源地址 (去重, 保序): 海报、封面、预告片、各站剧照, 以及下架片剧照的存档键."""
    refs: list[str] = []
    seen: set[str] = set()

    def add(values: Iterable[str]) -> None:
        for value in values:
            if value and value not in seen:
                seen.add(value)
                refs.append(value)

    add(meta.poster_urls or [])
    add(meta.thumb_urls or [])
    add(meta.trailer_urls or [])
    for site_urls in (meta.extrafanart_urls or {}).values():
        add(site_urls)
        add(archive_refs(site_urls))
    return refs


def _aliases(row: Resource) -> set[str]:
    """同一行资源可能被写成 URL 本身, 也可能被写成内部地址 ``/api/resources/{hash}``."""
    return {row.url, f"{RESOURCE_URL_PREFIX}/{_url_hash(row.url)}"}


async def live_refs(repo: Repository) -> set[str]:
    """没弃置的影片与全部演员引用的资源地址 (原样字符串): 这些资源不能挪进 ``discarded/``."""
    found: set[str] = set()
    offset = 0
    while True:
        batch, _total = await repo.list_metadata(offset=offset, limit=_PAGE, discarded=False)
        if not batch:
            break
        for meta in batch:
            found.update(film_resource_refs(meta))
        offset += len(batch)
        if len(batch) < _PAGE:
            break
    offset = 0
    while True:
        actors = await repo.list_actors(offset=offset, limit=_PAGE)
        if not actors:
            break
        for actor in actors:
            found.update(u for u in (actor.image_urls or []) if u)
        offset += len(actors)
        if len(actors) < _PAGE:
            break
    return found


async def _rows(store: ResourceStore, refs: Iterable[str]) -> list[Resource]:
    rows: dict[str, Resource] = {}
    for ref in refs:
        row = await store.row_for_ref(ref)
        if row is not None:
            rows.setdefault(row.url, row)
    return list(rows.values())


async def _relocate_all(
    store: ResourceStore, rows: Iterable[Resource], *, to_discarded: bool, shared: set[str]
) -> MoveReport:
    report = MoveReport()
    for row in rows:
        if to_discarded and _aliases(row) & shared:
            report.shared += 1
            continue
        try:
            moved = await store.relocate(row.url, to_discarded=to_discarded)
        except OSError as exc:
            report.failed += 1
            logger.warning("discarded resource relocate failed", url=row.url, error=str(exc))
            continue
        if moved:
            if to_discarded:
                report.moved += 1
            else:
                report.restored += 1
    return report


async def discard_film_resources(
    repo: Repository, store: ResourceStore, meta: Metadata, *, live: set[str] | None = None
) -> MoveReport:
    """弃置: 这部片在数据目录里的文件挪进 ``discarded/``; 别的没弃置的片 / 演员也在引用的留在原处. ``live`` 给出时不再重算引用集."""
    shared = live if live is not None else await live_refs(repo)
    rows = await _rows(store, film_resource_refs(meta))
    report = await _relocate_all(store, rows, to_discarded=True, shared=shared)
    report.films = 1
    logger.info(
        "discarded film resources moved",
        number=meta.number,
        moved=report.moved,
        shared=report.shared,
        failed=report.failed,
    )
    return report


async def restore_film_resources(repo: Repository, store: ResourceStore, meta: Metadata) -> MoveReport:
    """取消弃置 (撤销或只清状态): 这部片挪进 ``discarded/`` 的文件挪回原处."""
    del repo
    rows = await _rows(store, film_resource_refs(meta))
    report = await _relocate_all(store, rows, to_discarded=False, shared=set())
    report.films = 1
    logger.info("discarded film resources restored", number=meta.number, restored=report.restored, failed=report.failed)
    return report


async def migrate_discarded_resources(repo: Repository, store: ResourceStore) -> MoveReport:
    """启动时对账 (可重复跑): 已弃置的片的文件都在 ``discarded/``; 已挪进去、却被没弃置的片或演员引用的挪回去.

    顺序: 先把 ``discarded/`` 里被没弃置的引用着的挪回 (含上次中断留下的), 再把每部弃置片没挪的挪进去. 两步都对已到位的不动.
    """
    live = await live_refs(repo)
    total = MoveReport()
    # 1. 没弃置的片 / 演员在用、却躺在 discarded/ 里的资源挪回原处
    pulled = [row for row in await store.list_all() if is_discarded_rel(row.file_path) and _aliases(row) & live]
    total.add(await _relocate_all(store, pulled, to_discarded=False, shared=set()))
    # 2. 弃置片的文件挪进去
    offset = 0
    while True:
        batch, _count = await repo.list_metadata(offset=offset, limit=_PAGE, discarded=True)
        if not batch:
            break
        for meta in batch:
            total.add(await discard_film_resources(repo, store, meta, live=live))
        offset += len(batch)
        if len(batch) < _PAGE:
            break
    total.films = offset
    return total


@dataclass(slots=True)
class DeleteReport:
    """「删除弃置片的数据」的结果."""

    deleted: int = 0
    numbers: list[str] = field(default_factory=list)
    resources_removed: int = 0
    bytes_freed: int = 0
    resource_failures: int = 0
    lineage_rows: int = 0
    lineage_error: str | None = None


async def _all_film_refs(repo: Repository) -> set[str]:
    """库里现存的全部影片 (弃置的也算) 与演员引用的资源地址."""
    found: set[str] = set()
    offset = 0
    while True:
        batch, _total = await repo.list_metadata(offset=offset, limit=_PAGE)
        if not batch:
            break
        for meta in batch:
            found.update(film_resource_refs(meta))
        offset += len(batch)
        if len(batch) < _PAGE:
            break
    offset = 0
    while True:
        actors = await repo.list_actors(offset=offset, limit=_PAGE)
        if not actors:
            break
        for actor in actors:
            found.update(u for u in (actor.image_urls or []) if u)
        offset += len(actors)
        if len(actors) < _PAGE:
            break
    return found


def _prune_discarded_dirs(root: Path) -> None:
    """删掉 ``discarded/`` 里清空后留下的空目录 (自下而上; 目录本身也在空了之后删)."""
    if not root.is_dir():
        return
    for dirpath, _dirs, _files in sorted(os.walk(root), key=lambda item: len(item[0]), reverse=True):
        try:
            Path(dirpath).rmdir()
        except OSError:
            continue


async def delete_discarded_data(
    repo: Repository,
    store: ResourceStore,
    lineage: LineageStore | None,
    *,
    metadata_id: int | None = None,
    expect_count: int | None = None,
) -> DeleteReport:
    """删除弃置片的项目数据 (只对已弃置的片): 数据库里影片与关联 (``repo.delete_discarded_metadata``)、第二层里属于它们的记录、
    数据目录里它们的缓存文件 (``discarded/`` 里的, 以及别处没人再引用的资源记录).

    **不碰 NAS / 115 上的任何文件**: 这里只经过资源库 (数据目录) 与两个数据库. 没弃置的片、演员也在引用的资源保留.
    ``metadata_id`` 为 ``None`` 即删全部, 此时 ``expect_count`` 是用户确认的数量 (对不上抛 ``DiscardedCountMismatch``).
    """
    deleted = await repo.delete_discarded_metadata(metadata_id, expect_count=expect_count)
    report = DeleteReport(
        deleted=len(deleted), numbers=[f"{f.number}|{f.variant}" if f.variant else f.number for f in deleted]
    )
    if not deleted:
        return report
    if lineage is not None:
        try:
            report.lineage_rows = await lineage.delete_film_records((f.id, f.number, f.variant) for f in deleted)
        except Exception as exc:
            report.lineage_error = str(exc)
            logger.warning("discarded films lineage cleanup failed", error=str(exc), exc_info=True)
    remaining = await _all_film_refs(repo)
    victims: dict[str, Resource] = {}
    for film in deleted:
        for row in await _rows(store, film_resource_refs(film)):
            if not (_aliases(row) & remaining):
                victims.setdefault(row.url, row)
    for url in victims:
        try:
            report.bytes_freed += await store.invalidate(url)
            report.resources_removed += 1
        except OSError as exc:
            report.resource_failures += 1
            logger.warning("discarded resource delete failed", url=url, error=str(exc))
    await asyncio.to_thread(_prune_discarded_dirs, store.data_dir / DISCARDED_DIRNAME)
    logger.warning(
        "discarded films data deleted",
        deleted=report.deleted,
        resources=report.resources_removed,
        bytes=report.bytes_freed,
        lineage_rows=report.lineage_rows,
        failures=report.resource_failures,
    )
    return report
