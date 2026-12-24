"""预告片本机缓存的到期清理.

预告片约 75 MB, 整理落盘到库里之后本机那份只是冗余. 但「落盘即删」会把记录和网址一起丢掉, 重新整理时又要重下
(下架的片可能已经下不回来). 这里改为: 落盘时只在 ``Resource.meta["placed"]`` 记下库内位置, 本机文件留到
「落盘满 N 天」或「库里影片数 (分段文件按影片计一次) 超过门槛」时才删,
且只删本机文件, 记录与网址保留 (``ResourceStore.offload_local``).
"""

import asyncio
import time
from collections.abc import Awaitable, Callable, Collection
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import TYPE_CHECKING

import structlog

from .. import failures  # (fork)
from ..db.models import MediaFileStatus, MediaSortField, Resource, SortOrder
from ..utils.path import existing_disk_path
from .resource_store import LOCAL_OFFLOADED, META_LOCAL, META_PLACED, ResourceStore, internal_url_hash

if TYPE_CHECKING:
    from ..config.manager import HotSettings
    from ..db.repository import Repository

logger = structlog.get_logger()

OFFLOAD_REASON_AGE = "placed_age"
OFFLOAD_REASON_LIBRARY_SIZE = "library_size"


@dataclass
class TrailerSweepResult:
    skipped_reason: str | None = None
    """整个例程被跳过的原因 (测试模式)."""
    offloaded: int = 0
    freed_bytes: int = 0
    kept: int = 0
    """已落盘但本轮不满足清理条件, 或库里那份核对不上因而保留的条数."""
    failed: list[tuple[str, str]] = field(default_factory=list)


def _earliest_placed(record: Resource) -> datetime | None:
    placed = (record.meta or {}).get(META_PLACED)
    if not isinstance(placed, list):
        return None
    times: list[datetime] = []
    for item in placed:
        if not isinstance(item, dict):
            continue
        try:
            at = datetime.fromisoformat(str(item.get("at")))
        except ValueError:
            continue
        times.append(at if at.tzinfo is not None else at.replace(tzinfo=UTC))
    return min(times) if times else None


def _placed_in_test_mode(record: Resource) -> bool:
    placed = (record.meta or {}).get(META_PLACED)
    return isinstance(placed, list) and any(isinstance(i, dict) and i.get("test_mode") for i in placed)


def _library_copy_matches(record: Resource, local_path: Path, local_size: int) -> bool:
    """至少一个落盘位置上的文件仍在, 且大小与本机文件一致. 只读 stat, 不碰库里的文件.

    库内路径解析 (跟随符号链接 / 联接) 后不能就是本机缓存文件本身: 否则指向本机文件的链接会让「库里那份」
    恰好存在, 删了本机文件库里就成了断链.
    """
    try:
        local_real = local_path.resolve()
    except OSError:
        return False
    placed = (record.meta or {}).get(META_PLACED)
    if not isinstance(placed, list):
        return False
    for item in placed:
        path = item.get("path") if isinstance(item, dict) else None
        if not isinstance(path, str) or not path:
            continue
        try:
            candidate = Path(path)
            if candidate.resolve() == local_real:
                continue
            if candidate.stat().st_size == local_size:
                return True
        except OSError:
            continue
    return False


async def sweep_placed_trailers(
    store: ResourceStore,
    *,
    keep_days: int,
    video_threshold: int,
    count_videos: Callable[[], Awaitable[int]],
    test_mode: bool,
    ledger_open: bool = False,
    now: datetime | None = None,
    held_urls: Collection[str] = (),
) -> TrailerSweepResult:
    """对已落盘的预告片资源, 满足任一条件就只删本机文件: 最早落盘时间距今 >= ``keep_days`` 天, 或
    ``count_videos()`` (库里存在的影片数, 分段文件按影片计一次) > ``video_threshold``.

    安全条件: 测试模式开着 (或关了但账本里还有可撤回的记录, 见 ``sweep_test_mode_state``) 时整体跳过 (撤回后库里那份会消失);
    测试模式下落盘的条目 (``placed[].test_mode``) 在账本未清空 (``ledger_open``) 前不清; 库里至少一处落盘位置的文件
    仍在且大小与本机文件一致才删. 单条失败记入结果, 不中断其余.
    """
    result = TrailerSweepResult()
    if test_mode:
        result.skipped_reason = "test_mode"
        return result
    current = now or datetime.now(UTC)
    over_size: bool | None = None  # 惰性计数: 没有已落盘的候选就不查库
    for record in await store.list_placed():
        meta = record.meta or {}
        local = meta.get(META_LOCAL)
        if not meta.get(META_PLACED) or (isinstance(local, dict) and local.get("state") == LOCAL_OFFLOADED):
            continue
        placed_at = _earliest_placed(record)
        if placed_at is None:
            continue
        if record.url in held_urls:  # (fork) 暂停处理影片的预告片不自动删
            result.kept += 1
            continue
        if ledger_open and _placed_in_test_mode(record):
            result.kept += 1
            continue
        reason: str | None = None
        if current - placed_at >= timedelta(days=keep_days):
            reason = OFFLOAD_REASON_AGE
        else:
            if over_size is None:
                over_size = await count_videos() > video_threshold
            if over_size:
                reason = OFFLOAD_REASON_LIBRARY_SIZE
        if reason is None:
            result.kept += 1
            continue
        local_path = store.full_path(record)
        try:
            local_size = local_path.stat().st_size
        except OSError:
            continue  # 本机文件本来就不在, 没有可清的
        if not await asyncio.to_thread(_library_copy_matches, record, local_path, local_size):
            logger.warning("trailer kept: library copy not verified", url=record.url)
            result.kept += 1
            continue
        if record.content_hash is None:
            logger.warning("trailer kept: no content hash to verify against", url=record.url)
            result.kept += 1
            continue
        try:
            # 把核对时的哈希交给锁内复核: 核对之后整理 / 重下换了本机文件, 就不删新的那份
            freed = await store.offload_local(record.url, reason, expect_hash=record.content_hash)
        except OSError as exc:
            logger.warning("trailer offload failed", url=record.url, error=str(exc))
            result.failed.append((record.url, str(exc)))
            continue
        if freed:
            result.offloaded += 1
            result.freed_bytes += freed
    if result.offloaded or result.failed:
        logger.info(
            "placed trailers offloaded",
            offloaded=result.offloaded,
            freed_bytes=result.freed_bytes,
            kept=result.kept,
            failed=len(result.failed),
        )
    return result


_VIDEO_PAGE = 500


async def _count_films(repo: Repository, *, on_disk: bool, stop_after: int | None) -> int:
    """分页读媒体文件行, 按影片去重计数; ``on_disk`` 时逐个核对盘上存在 (媒体库在 SMB 上时每个文件一次 stat)."""
    seen: set[tuple[str, int | str]] = set()
    offset = 0
    while True:
        batch = await repo.list_media_files(
            status=[MediaFileStatus.PENDING, MediaFileStatus.SCRAPED, MediaFileStatus.FAILED],
            limit=_VIDEO_PAGE,
            offset=offset,
            sort_by=MediaSortField.PATH,
            order=SortOrder.ASC,
        )
        if not batch:
            break
        if on_disk:
            present = await asyncio.to_thread(lambda b=batch: [existing_disk_path(row.path) is not None for row in b])
        else:
            present = [True] * len(batch)
        for row, exists in zip(batch, present, strict=True):
            if not exists:
                continue
            if row.metadata_id is not None:
                seen.add(("m", row.metadata_id))
            elif row.number:
                seen.add(("n", row.number))
            else:
                seen.add(("p", row.path))
        if stop_after is not None and len(seen) > stop_after:
            break
        offset += len(batch)
        if len(batch) < _VIDEO_PAGE:
            break
    return len(seen)


async def count_existing_films(repo: Repository, *, stop_after: int | None = None) -> int:
    """库里「有存在的媒体文件」的不同影片 / 条目数: 不含用户标为跳过 (``SKIP``) 的、盘上已不存在的 (缺失文件由
    CLEANUP 任务删行, 在那之前行还在) ; 分段文件 (同一影片的 CD1 / CD2) 按影片只算一次 (``metadata_id``,
    没有就按番号, 再没有就按路径). 口径宁小勿大, 门槛判定更保守 (少删).

    给出 ``stop_after`` 时返回值只保证与它的大小关系正确 (超过它即可提前返回). 此时先按库里的行状态数一遍
    (不碰文件系统, 是盘上存在数的上界): 上界不超过 ``stop_after`` 就直接返回, 媒体库在 SMB 上也不必逐个 stat;
    只有上界已超过门槛时才逐个核对盘上存在. 不给 ``stop_after`` 时总是逐个核对, 返回精确值.
    """
    if stop_after is not None:
        upper = await _count_films(repo, on_disk=False, stop_after=stop_after)
        if upper <= stop_after:
            return upper
    return await _count_films(repo, on_disk=True, stop_after=stop_after)


async def sweep_test_mode_state(hot: HotSettings | None) -> tuple[bool, bool]:
    """``(整个清理要跳过, 账本里还有记录)``.

    测试模式开着, 或已关但账本里还有可撤回的记录 (撤回不看开关, 撤回后库里那份预告片会消失) 都要跳过.
    ``hot`` 为 ``None`` (拿不到设置) 时只看账本.
    """
    from ..library.journal import get_journal  # 延迟导入: 避免 media 与 library 包互相导入

    journal = get_journal()

    def read() -> tuple[bool, bool]:
        entries = journal.entries()
        return any(e.effective for e in entries), bool(entries)

    pending, any_entries = await asyncio.to_thread(read)
    return bool((hot is not None and hot.test_mode.enabled) or journal.active or pending), any_entries


async def sweep_placed_trailers_for(
    store: ResourceStore, repo: Repository, hot: HotSettings, *, test_mode: bool | None = None
) -> TrailerSweepResult | None:
    """按设置跑一次清理 (整理任务结束后、应用启动时调用). 出错只记日志, 不影响调用方; 出错返回 None.

    ``test_mode`` 不给时按 ``sweep_test_mode_state`` 现查 (设置 + 账本); 给了就只用它, 不看账本 (仅测试用).
    「存在的视频数」口径见 ``count_existing_films``.
    """

    async def count_videos() -> int:
        return await count_existing_films(repo, stop_after=hot.scraping.trailer_offload_video_threshold)

    try:
        with failures.watch("trailer_sweep", "预告片缓存清理一直失败"):
            ledger_open = False
            if test_mode is None:
                test_mode, ledger_open = await sweep_test_mode_state(hot)
            return await sweep_placed_trailers(
                store,
                keep_days=hot.scraping.trailer_keep_days,
                video_threshold=hot.scraping.trailer_offload_video_threshold,
                count_videos=count_videos,
                test_mode=test_mode,
                ledger_open=ledger_open,
                held_urls=await _held_trailer_urls(repo, store),
            )
    except Exception:
        logger.warning("trailer sweep failed", exc_info=True)
        return None


async def _held_trailer_urls(repo: Repository, store: ResourceStore) -> set[str]:
    """(fork) 暂停处理影片的预告片资源 locator."""
    out: set[str] = set()
    for film in await repo.held_films():
        for url in film.trailer_urls or []:
            token = internal_url_hash(url)
            found = await store.get_by_url_hash(token) if token is not None else None
            out.add(found[0].url if found is not None else url)
    return out


SWEEP_MIN_INTERVAL_SECONDS = 3600.0
"""整理任务触发的清理, 进程内两次之间至少隔这么久 (应用启动那次不受限也不占额度)."""

_last_scheduled: float | None = None
_background: set[asyncio.Task[TrailerSweepResult | None]] = set()
_shutting_down = False
"""应用正在关闭: 置位后 ``schedule_trailer_sweep`` 一律拒绝 (关闭时还在收尾的整理不能再安排新清理)."""


def reset_sweep_throttle() -> None:
    """清掉节流记录 (测试用)."""
    global _last_scheduled, _shutting_down
    _last_scheduled = None
    _shutting_down = False


def begin_sweep_shutdown() -> None:
    """关闭应用开头调用: 此后不再接受新的清理安排 (已在跑的由 ``cancel_background_sweeps`` 取消)."""
    global _shutting_down
    _shutting_down = True


def schedule_trailer_sweep(
    store: ResourceStore, repo: Repository, hot: Callable[[], HotSettings], *, startup: bool = False
) -> asyncio.Task[TrailerSweepResult | None] | None:
    """整理任务结束后调用: 后台跑一次清理, 不阻塞也不影响整理任务的状态 (清理期间取消整理任务不会波及它).

    进程内节流: 距上一次安排不到 ``SWEEP_MIN_INTERVAL_SECONDS``, 或上一次还没跑完就不再安排, 返回 ``None``.
    清理本身出错只记日志. ``startup=True`` (应用启动那次) 不受间隔限制也不占额度, 但同样登记进 ``_background``,
    与整理触发的清理互斥 (不同时跑), 关闭时一并取消.
    """
    global _last_scheduled
    if _shutting_down:
        return None
    now = time.monotonic()
    if not startup and _last_scheduled is not None and now - _last_scheduled < SWEEP_MIN_INTERVAL_SECONDS:
        return None
    if any(not task.done() for task in _background):
        return None
    if not startup:
        _last_scheduled = now
    task = asyncio.create_task(sweep_placed_trailers_for(store, repo, hot()))
    _background.add(task)
    task.add_done_callback(_background.discard)
    return task


async def cancel_background_sweeps() -> None:
    """关闭应用时调用: 取消并等待所有后台清理结束 (之后才能关数据库引擎)."""
    tasks = [task for task in _background if not task.done()]
    for task in tasks:
        task.cancel()
    if tasks:
        await asyncio.gather(*tasks, return_exceptions=True)
