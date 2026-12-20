"""排期与链接筛选 (纯函数).

排期规则 (用户 2026-12-14 定):

- 发售日已知 (来自「想要」清单且片库有发售日): 第一次搜索在发售日 + 7 天, 之后每 7 天一次, 到发售日 + 90 天为止.
- 发售日未知、或用户手动添加: 加入后立即搜, 之后每 7 天一次, 到加入后 + 90 天为止. 手动添加的片用户明说要找, 不看发售日.
- 找到达到目标 (``forum.stop_min_quality`` + ``forum.stop_require_subtitle``, 见 ``forum.target``) 的链接, 或片库里已有达到目标的视频, 即停止追踪; 只找到低画质 / 无字幕的继续每周搜到截止.
- 某次因为板块次数用完而没下载的, 次日 (北京时间 0 点重置后的那次定时任务) 再来, 不占一周的间隔.
"""

from __future__ import annotations

from collections.abc import Callable, Collection, Sequence
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta, timezone

from ..enums import ForumSource

BEIJING = timezone(timedelta(hours=8))
"""站方次数重置的时区 (北京时间 0 点; 中国没有夏令时, 用固定偏移)."""

FIRST_DELAY = timedelta(days=7)
SEARCH_INTERVAL = timedelta(days=7)
TRACK_WINDOW = timedelta(days=90)

ORIGIN_WANTED = "wanted"
ORIGIN_MANUAL = "manual"
ORIGIN_DOWNLOAD = "download"
"""用户在「下载列表」里选了马上开始 / 定时搜索的番号 (见 ``amane.downloads``): 排期同手动 (不看发售日), 来源不被手动添加 / 想要同步改写, 也不能在追踪列表里删 (要在下载列表里取消)."""

#: 搜索结果类别 (记进追踪项的 ``last_result``).
RESULT_FOUND = "found"
RESULT_NO_CANDIDATES = "no_candidates"
RESULT_QUOTA_SKIPPED = "quota_skipped"
RESULT_FAILED = "failed"
RESULT_EXPIRED = "expired"
RESULT_BELOW_TARGET = "below_target"
"""找到了链接但没达到停止条件 (画质不够 / 没有中文字幕): 继续每周搜到截止."""
RESULT_IN_LIBRARY = "in_library"
"""片库里已有达到目标画质的视频: 停止追踪."""


@dataclass(frozen=True, slots=True)
class Schedule:
    next_search_at: datetime | None
    """下次搜索时间; ``None`` = 不再搜索."""
    stop_after: datetime | None


def _midnight(day: date) -> datetime:
    """该日北京时间 0 点 (与每周节奏、次数重置同一个日界)."""
    return datetime(day.year, day.month, day.day, tzinfo=BEIJING).astimezone(UTC)


def initial_schedule(origin: str, release: date | None, now: datetime) -> Schedule:
    """新追踪项的第一次排期. 窗口在加入时就已过期的 (发售日 + 90 天早于现在) 不再搜索."""
    if origin == ORIGIN_WANTED and release is not None:
        first = _midnight(release) + FIRST_DELAY
        stop = _midnight(release) + TRACK_WINDOW
        return Schedule(first if now <= stop else None, stop)
    return Schedule(now, now + TRACK_WINDOW)


def next_reset_after(now: datetime) -> datetime:
    """下一个北京时间 0 点 (站方每日次数的重置时刻)."""
    local = now.astimezone(BEIJING)
    midnight = datetime(local.year, local.month, local.day, tzinfo=BEIJING) + timedelta(days=1)
    return midnight.astimezone(UTC)


def next_after_search(
    now: datetime, stop_after: datetime | None, *, found: bool, quota_skipped: bool
) -> datetime | None:
    """一次搜索结束后的下次搜索时间; ``None`` = 不再搜索 (找到了, 或已过截止)."""
    if found:
        return None
    if stop_after is not None and now >= stop_after:
        return None
    # 每周一次对齐到北京时间日界 (第 7 个 0 点): 定时任务在 0:10 入队, 执行时刻 (now) 晚于入队, 直接 +7 天会错过下一周的那次入队
    candidate = (
        next_reset_after(now) + (SEARCH_INTERVAL - timedelta(days=1)) if not quota_skipped else next_reset_after(now)
    )
    if stop_after is not None and candidate > stop_after:
        candidate = stop_after  # 截止当天最后搜一次
    return candidate


def select_links[T](
    links: Sequence[T],
    source_of: Callable[[T], str],
    priority: Sequence[ForumSource],
    *,
    only: Collection[str] | None = None,
    first_only: bool = False,
) -> list[T]:
    """链接清单的筛选与排序: 只留 ``only`` 里的来源 (空 / ``None`` = 全部), 按 ``priority`` 排; ``first_only`` 只留优先级最高且有结果的那一个来源.

    一个番号的全部链接一起传入 (``first_only`` 是按番号算的); 不在 ``priority`` 里的来源排在最后.
    """
    rank = {str(source): index for index, source in enumerate(priority)}
    allowed = [link for link in links if not only or source_of(link) in only]
    ordered = sorted(allowed, key=lambda link: rank.get(source_of(link), len(rank)))
    if not first_only or not ordered:
        return ordered
    first = source_of(ordered[0])
    return [link for link in ordered if source_of(link) == first]
