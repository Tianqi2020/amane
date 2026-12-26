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
import hashlib
import json
import os
import uuid
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any, Protocol

import structlog

from ..db import raw_archive
from ..db.discard import DiscardedCountMismatch
from ..library import fsops, outputs
from ..sources.film_delete import delete_film_sources
from ..sources.purge import _read_lineage_shas
from ..undo import ROWS_KIND, encode_row, new_batch
from .archive_still import archive_refs
from .resource_store import (
    DISCARDED_DIRNAME,
    RESOURCE_URL_PREFIX,
    ResourceStore,
    _url_hash,
    internal_url_hash,
)

if TYPE_CHECKING:
    from collections.abc import Iterable

    from ..db.models import Metadata, Resource
    from ..db.repository import Repository
    from ..lineage.store import LineageStore
    from ..sources.store import SourcesStore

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
    conflicts: int = 0
    """挪回时原处已有不同内容、两份都留着的资源数."""

    def add(self, other: MoveReport) -> None:
        self.moved += other.moved
        self.restored += other.restored
        self.shared += other.shared
        self.failed += other.failed
        self.conflicts += other.conflicts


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
    films, actor_images = await repo.live_resource_columns()
    found: set[str] = set()
    for film in films:
        found.update(film_resource_refs(film))
    for urls in actor_images:
        found.update(u for u in urls if u)
    # 内部地址带查询串 / 后缀的写法归一成 ``/api/resources/{hash}`` (同清理缓存的判定)
    found.update(f"{RESOURCE_URL_PREFIX}/{h}" for ref in list(found) if (h := internal_url_hash(ref)) is not None)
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

        def conflict() -> None:
            report.conflicts += 1

        try:
            moved = await store.relocate(row.url, to_discarded=to_discarded, on_conflict=conflict)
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


def _packed(meta: Metadata) -> bool:
    """这部弃置片的缓存已打成 ``.internal`` (每个压缩包旁都记了)."""
    archives = (meta.discard or {}).get("archives") or []
    return bool(archives) and all(a.get("internal_path") for a in archives)


async def migrate_discarded_resources(repo: Repository, store: ResourceStore) -> MoveReport:
    """启动时对账 (可重复跑): 已弃置的片的文件都在 ``discarded/``; 已挪进去、却被没弃置的片或演员引用的挪回去.

    顺序: 先把 ``discarded/`` 里被没弃置的引用着的挪回 (含上次中断留下的), 再把每部弃置片没挪的挪进去. 两步都对已到位的不动.
    """
    total = MoveReport()
    moved_rows = await store.list_discarded_rows()
    _films, discarded_total = await repo.list_metadata(limit=1, discarded=True)
    if not moved_rows and not discarded_total:
        return total
    live = await live_refs(repo)
    # 1. 没弃置的片 / 演员在用、却躺在 discarded/ 里的资源挪回原处
    pulled = [row for row in moved_rows if _aliases(row) & live]
    total.add(await _relocate_all(store, pulled, to_discarded=False, shared=set()))
    # 2. 弃置片的文件挪进去
    offset = 0
    while True:
        batch, _count = await repo.list_metadata(offset=offset, limit=_PAGE, discarded=True)
        if not batch:
            break
        held = await repo.held_metadata_ids([meta.id for meta in batch])  # (fork) 暂停处理的片文件不挪
        for meta in batch:
            if meta.id in held or _packed(
                meta
            ):  # 本机缓存已打成 .internal: 之后按需重下的图片 (同「没下载的片」) 留在原处
                continue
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
    sources_rows: int = 0
    sources_error: str | None = None


class DiscardedDeleteUnavailable(RuntimeError):
    """第一层 / 第二层 / 备份目录此刻不可写: 什么都没删 (接口返回 503)."""


@dataclass(frozen=True, slots=True)
class DeleteStores:
    """删除要动的另外两层."""

    lineage: LineageStore | None
    sources: SourcesStore | None


PENDING_FILE = "discard-pending-deletes.json"
"""数据目录里「主库已删、别处还没清完」的清单; 启动时补做."""
_DELETE_LOCK = asyncio.Lock()


def ids_digest(ids: Iterable[int]) -> str:
    """弃置片 id 集合的摘要: 确认「删全部」时靠它发现「数量没变、换了一批」."""
    return hashlib.sha256(json.dumps(sorted(ids), separators=(",", ":")).encode("ascii")).hexdigest()


async def discarded_films(repo: Repository) -> list[Metadata]:
    films: list[Metadata] = []
    while True:
        batch, _total = await repo.list_metadata(offset=len(films), limit=_PAGE, discarded=True)
        films.extend(batch)
        if len(batch) < _PAGE:
            return films


async def _all_film_refs(repo: Repository) -> set[str]:
    """库里现存的全部影片 (弃置的也算) 与演员引用的资源地址 (同清理缓存用的归一方式)."""
    from ..handlers.file import collect_live_resource_refs  # 处理器层引用本模块, 这里按需导入避免成环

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
    urls, hashes = await collect_live_resource_refs(repo)
    found.update(urls)
    found.update(f"{RESOURCE_URL_PREFIX}/{h}" for h in hashes)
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


def _load_pending(data_dir: Path) -> list[dict[str, Any]]:
    path = data_dir / PENDING_FILE
    try:
        entries = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(entries, list) or not all(isinstance(e, dict) and "id" in e for e in entries):
            raise ValueError("格式不对")
    except FileNotFoundError:
        return []
    except ValueError as exc:  # 坏文件放到一边 (留着排查), 当没有继续
        aside = path.with_name(f"{path.name}.broken-{uuid.uuid4().hex[:8]}")
        path.replace(aside)
        logger.warning("pending delete list unreadable, set aside", path=str(aside), error=str(exc))
        return []
    return entries


def _save_pending(data_dir: Path, entries: list[dict[str, Any]]) -> None:
    path = data_dir / PENDING_FILE
    if not entries:
        path.unlink(missing_ok=True)
        return
    temp = path.with_name(f"{path.name}.{uuid.uuid4().hex[:8]}.tmp")
    temp.write_text(json.dumps(entries, ensure_ascii=False), encoding="utf-8")
    temp.replace(path)


async def _preflight(stores: DeleteStores) -> None:
    """删主库之前确认另外两层能写, 备份目录已设好; 否则什么都不删."""
    if stores.lineage is None or stores.sources is None or raw_archive.get_archive_dir() is None:
        raise DiscardedDeleteUnavailable("第一层、第二层或备份目录此刻不可用, 没有删任何数据")
    try:
        await stores.lineage.check_writable()
        conn = await stores.sources.connection()
        async with stores.sources.write_lock:
            await conn.execute("BEGIN IMMEDIATE")
            await conn.rollback()
        if stores.sources.pages is not None:
            await stores.sources.pages.list_shas(None, 1)
    except Exception as exc:
        raise DiscardedDeleteUnavailable(f"第一层或第二层不可写, 没有删任何数据: {exc}") from exc


async def delete_discarded_data(
    repo: Repository,
    store: ResourceStore,
    stores: DeleteStores,
    *,
    metadata_id: int | None = None,
    expect_count: int | None = None,
    expect_digest: str | None = None,
) -> DeleteReport:
    """``_delete_discarded_data`` 加锁版: 删除与启动补做整个流程串行 (待清清单是读改写)."""
    async with _DELETE_LOCK:
        return await _delete_discarded_data(
            repo, store, stores, metadata_id=metadata_id, expect_count=expect_count, expect_digest=expect_digest
        )


async def _delete_discarded_data(
    repo: Repository,
    store: ResourceStore,
    stores: DeleteStores,
    *,
    metadata_id: int | None = None,
    expect_count: int | None = None,
    expect_digest: str | None = None,
) -> DeleteReport:
    """删除弃置片的项目数据 (只对已弃置的片): 主库影片与关联、第二层记录、第一层专属快照与原始页面、数据目录里的缓存文件.

    顺序: 确认另外两层可写 -> 整批备份进本机 jsonl (写不成不删) -> 记待清清单 -> 删主库 -> 第二层 -> 第一层 -> 缓存文件.
    主库删掉之后任一步没做完, 清单里留着它, 启动时补做 (``finish_pending_deletes``).
    **不碰 NAS / 115 上的任何文件** (``.data`` / ``.internal`` / rar 原样). ``metadata_id`` 为 ``None`` 即删全部,
    此时必须给 ``expect_count`` (缺了抛 ``ValueError``); 数量或 ``expect_digest`` 对不上抛 ``DiscardedCountMismatch``.
    """
    if metadata_id is None and expect_count is None:
        raise ValueError("删除全部弃置片必须给出确认数量")
    await _preflight(stores)
    if metadata_id is None:
        films = await discarded_films(repo)
        if len(films) != expect_count or (
            expect_digest is not None and ids_digest(m.id or 0 for m in films) != expect_digest
        ):
            raise DiscardedCountMismatch(len(films))
    else:
        one = await repo.get_metadata(metadata_id)
        films = [one] if one is not None and one.discarded_at is not None else []
    if not films:
        return DeleteReport()
    now = datetime.now(UTC).isoformat()
    backup = [
        {
            "archived_at": now,
            "kind": "discard_delete:metadata",
            "reason": "discard_delete",
            "subject_id": m.id,
            "subject": m.number,
            "row": m.model_dump(mode="json"),
        }
        for m in films
    ]
    if not await asyncio.to_thread(raw_archive.archive_rows, backup):
        raise DiscardedDeleteUnavailable("删除前的备份写入失败, 没有删任何数据")
    batch = new_batch()  # (fork) 主库、缓存文件、各层记录同一个批次, 可整批放回
    entries = [
        {
            "id": m.id,
            "number": m.number,
            "variant": m.variant,
            "refs": film_resource_refs(m),
            "created_at": m.created_at.isoformat(),
            "deleted_at": now,
            "batch": batch,
        }
        for m in films
    ]
    data_dir = store.data_dir
    await asyncio.to_thread(_save_pending, data_dir, _load_pending(data_dir) + entries)
    deleted = await repo.delete_discarded_metadata(
        metadata_id, expect_count=expect_count, only_ids={m.id for m in films if m.id is not None}, batch=batch
    )
    report = DeleteReport(
        deleted=len(deleted), numbers=[f"{f.number}|{f.variant}" if f.variant else f.number for f in deleted]
    )
    gone = {f.id for f in deleted}
    await _cleanup(repo, store, stores, [e for e in entries if e["id"] in gone], report)
    keep_ids = {e["id"] for e in entries} - gone
    if keep_ids:
        await asyncio.to_thread(
            _save_pending, data_dir, [e for e in _load_pending(data_dir) if e["id"] not in keep_ids]
        )
    logger.warning(
        "discarded films data deleted",
        deleted=report.deleted,
        resources=report.resources_removed,
        lineage_rows=report.lineage_rows,
        sources_rows=report.sources_rows,
        failures=report.resource_failures,
    )
    return report


async def _keep_rows(
    repo: Repository, title: str, batch: str | None, found: list[tuple[str, dict[str, list[dict[str, Any]]]]]
) -> None:
    """(fork) 第一、二层要删的行记进修改记录."""
    payload = {
        "stores": [
            {"db": str(db), "tables": {table: [encode_row(r) for r in rows] for table, rows in tables.items()}}
            for db, tables in found
        ]
    }
    await repo.record_kept(kind=ROWS_KIND, title=title, action="delete_discarded", batch=batch, payload=payload)


async def _cleanup(
    repo: Repository,
    store: ResourceStore,
    stores: DeleteStores,
    entries: list[dict[str, Any]],
    report: DeleteReport,
    *,
    before: dict[int, str] | None = None,
) -> None:
    """主库之外的清理 (可重复跑). 全部做完的条目从待清清单里去掉."""
    if not entries:
        return
    films = [(int(e["id"]), str(e["number"]), str(e["variant"])) for e in entries]
    batch = entries[0].get("batch")  # (fork)
    label = f"删除弃置片数据: {films[0][1]}" if len(films) == 1 else f"删除弃置片数据 ({len(films)} 部)"

    async def keep_lineage(tables: dict[str, list[dict[str, Any]]]) -> None:
        assert stores.lineage is not None
        await _keep_rows(repo, f"{label}: 第二层记录", batch, [(stores.lineage.path, tables)])

    async def keep_sources(found: list[tuple[str, dict[str, list[dict[str, Any]]]]]) -> None:
        await _keep_rows(repo, f"{label}: 第一层记录", batch, found)

    if stores.lineage is None:
        report.lineage_error = "第二层不可用, 下次启动时补清"
    else:
        try:
            report.lineage_rows = await stores.lineage.delete_film_records(films, before=before, keep=keep_lineage)
        except Exception as exc:
            report.lineage_error = str(exc)
            logger.warning("discarded films lineage cleanup failed", error=str(exc), exc_info=True)
    remaining = await _all_film_refs(repo)
    if stores.sources is None or stores.lineage is None or report.lineage_error:
        report.sources_error = "第一层要等第二层清完才能清, 下次启动时补清"
    else:
        try:
            lineage_shas = await asyncio.to_thread(_read_lineage_shas, Path(stores.lineage.path))
            report.sources_rows = await delete_film_sources(
                stores.sources,
                [(f[0], f[1]) for f in films],
                numbers_with_siblings=await repo.numbers_present([f[1] for f in films]),
                urls_still_used=remaining,
                lineage_shas=lineage_shas,
                before=before,
                keep=keep_sources,
            )
        except Exception as exc:
            report.sources_error = str(exc)
            logger.warning("discarded films sources cleanup failed", error=str(exc), exc_info=True)
    victims: dict[str, Resource] = {}
    for entry in entries:
        for row in await _rows(store, entry["refs"]):
            if not (_aliases(row) & remaining):
                victims.setdefault(row.url, row)
    # (fork) 先挪进修改记录旁边 (放得回), 下面的删除只剩记录要清
    kept: list[Path] = []
    sizes: dict[str, int] = {}
    for url, row in victims.items():
        paths = [
            p for p in [store.full_path(row), *store.registered_products(row)] if store.contains(p) and p.is_file()
        ]
        kept += paths
        sizes[url] = sum(p.stat().st_size for p in paths)
    stuck = set(
        await repo.keep_resource_files(
            data_dir=store.data_dir, urls=list(victims), files=kept, title=f"{label}: 缓存文件", batch=batch
        )
    )
    for url, row in victims.items():
        if stuck.intersection([store.full_path(row), *store.registered_products(row)]):  # (fork) 没留成就不删
            report.resource_failures += 1
            logger.warning("discarded resource kept: file busy", url=url)
            continue
        try:
            path = store.full_path(row)
            if store.contains(path) and path.is_file():  # 挪不走的 (不在数据目录里) 照旧删
                await asyncio.to_thread(
                    fsops.remove, path, missing_ok=True, kind=outputs.OutputKind.OTHER, own_new_file=True
                )
            report.bytes_freed += sizes[url] + await store.invalidate(url)
            report.resources_removed += 1
        except OSError as exc:
            report.resource_failures += 1
            logger.warning("discarded resource delete failed", url=url, error=str(exc))
    await asyncio.to_thread(_prune_discarded_dirs, store.data_dir / DISCARDED_DIRNAME)
    if report.lineage_error is None and report.sources_error is None and not report.resource_failures:
        done = {f[0] for f in films}
        await asyncio.to_thread(
            _save_pending, store.data_dir, [e for e in _load_pending(store.data_dir) if e["id"] not in done]
        )


async def finish_pending_deletes(repo: Repository, store: ResourceStore, stores: DeleteStores) -> DeleteReport:
    """启动时补做上次没清完的部分.

    主库里还是同一部片 (id、番号、版本、入库时间都对) 说明删除没发生, 只从清单里去掉. 删除之后同号又入了库 (或 id 被
    别的片占了) 时, 第一、二层只删删除时间之前写的行, 不动新片的记录.
    """
    async with _DELETE_LOCK:
        pending = await asyncio.to_thread(_load_pending, store.data_dir)
        report = DeleteReport()
        if not pending:
            return report
        cutoffs: dict[int, str] = {}
        present: set[int] = set()
        for entry in pending:
            film = await repo.get_metadata(int(entry["id"]))
            if film is not None and (film.number, film.variant, film.created_at.isoformat()) == (
                entry.get("number"),
                entry.get("variant"),
                entry.get("created_at"),
            ):
                present.add(entry["id"])
                continue
            if entry.get("deleted_at") and (film is not None or await repo.numbers_present([str(entry["number"])])):
                # 记录的时间只到秒: 按整秒比, 删除那一秒内的宁可留着
                at = datetime.fromisoformat(str(entry["deleted_at"])).replace(microsecond=0)
                cutoffs[int(entry["id"])] = at.isoformat()
        if present:
            pending = [e for e in pending if e["id"] not in present]
            await asyncio.to_thread(_save_pending, store.data_dir, pending)
        held = await repo.held_numbers([str(e["number"]) for e in pending])  # (fork) 暂停处理的留在清单里不删
        if due := [e for e in pending if str(e["number"]) not in held]:
            await _cleanup(repo, store, stores, due, report, before=cutoffs)
        return report
