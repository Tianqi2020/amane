"""预告片本机缓存的到期清理.

预告片约 75 MB, 整理落盘到库里之后本机那份只是冗余. 但「落盘即删」会把记录和网址一起丢掉, 重新整理时又要重下
(下架的片可能已经下不回来). 这里改为: 落盘时只在 ``Resource.meta["placed"]`` 记下库内位置, 本机文件留到
「落盘满 N 天」或「库里影片文件数超过门槛」时才删, 且只删本机文件, 记录与网址保留 (``ResourceStore.offload_local``).
"""

import asyncio
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import TYPE_CHECKING

import structlog

from ..db.models import MediaFileStatus, Resource
from .resource_store import LOCAL_OFFLOADED, META_LOCAL, META_PLACED, ResourceStore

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


def _library_copy_matches(record: Resource, local_size: int) -> bool:
    """至少一个落盘位置上的文件仍在, 且大小与本机文件一致. 只读 stat, 不碰库里的文件."""
    placed = (record.meta or {}).get(META_PLACED)
    if not isinstance(placed, list):
        return False
    for item in placed:
        path = item.get("path") if isinstance(item, dict) else None
        if not isinstance(path, str) or not path:
            continue
        try:
            if Path(path).stat().st_size == local_size:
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
    now: datetime | None = None,
) -> TrailerSweepResult:
    """对已落盘的预告片资源, 满足任一条件就只删本机文件: 最早落盘时间距今 >= ``keep_days`` 天, 或
    ``count_videos()`` (库里存在的影片文件数) > ``video_threshold``.

    安全条件: 测试模式开着时整体跳过 (测试模式能撤回整理, 撤回后库里那份会消失); 库里至少一处落盘位置的文件仍在且
    大小与本机文件一致才删. 单条失败记入结果, 不中断其余.
    """
    result = TrailerSweepResult()
    if test_mode:
        result.skipped_reason = "test_mode"
        return result
    current = now or datetime.now(UTC)
    over_size: bool | None = None  # 惰性计数: 没有已落盘的候选就不查库
    for record in await store.list_all():
        meta = record.meta or {}
        local = meta.get(META_LOCAL)
        if not meta.get(META_PLACED) or (isinstance(local, dict) and local.get("state") == LOCAL_OFFLOADED):
            continue
        placed_at = _earliest_placed(record)
        if placed_at is None:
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
        if not await asyncio.to_thread(_library_copy_matches, record, local_size):
            logger.warning("trailer kept: library copy not verified", url=record.url)
            result.kept += 1
            continue
        try:
            freed = await store.offload_local(record.url, reason)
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


async def sweep_placed_trailers_for(
    store: ResourceStore, repo: Repository, hot: HotSettings, *, test_mode: bool
) -> TrailerSweepResult | None:
    """按设置跑一次清理 (整理任务结束后、应用启动时调用). 出错只记日志, 不影响调用方; 出错返回 None.

    「存在的视频数」口径: 媒体文件表里的行数, 不含用户标为跳过 (``SKIP``) 的. 缺失文件由 CLEANUP 任务删行, 所以行数
    近似「盘上存在」; 取偏小的口径, 门槛判定更保守 (少删).
    """

    async def count_videos() -> int:
        return await repo.count_media_files(
            status=[MediaFileStatus.PENDING, MediaFileStatus.SCRAPED, MediaFileStatus.FAILED]
        )

    try:
        return await sweep_placed_trailers(
            store,
            keep_days=hot.scraping.trailer_keep_days,
            video_threshold=hot.scraping.trailer_offload_video_threshold,
            count_videos=count_videos,
            test_mode=test_mode,
        )
    except Exception:
        logger.warning("trailer sweep failed", exc_info=True)
        return None
