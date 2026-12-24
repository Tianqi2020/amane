"""下载请求的显示状态 (纯函数): 请求行 + 论坛追踪项 + 已抽出的链接 -> 界面上的状态.

请求本身只存 ``active`` / ``canceled`` / ``done``; 「待下载 / 有链接 / 没找到」与搜索阶段都是实时算出来的, 不落库.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from enum import StrEnum
from typing import TYPE_CHECKING

from ..enums import ForumQuality, ForumSource
from ..forum.link_merge import count_distinct
from ..forum.plan import RESULT_EXPIRED
from ..forum.quality import parse_quality
from ..forum.target import links_meet_target, quality_rank

if TYPE_CHECKING:
    from ..config import ForumConfig
    from ..db.repos import DownloadRow, LinkFact, TrackingRow


class DownloadState(StrEnum):
    """请求进行中时的显示状态."""

    PENDING = "pending"
    """待下载: 在下载列表里, 还没找到视频链接 (只有外挂字幕文件也算还没找到)."""
    HAS_LINKS = "has_links"
    """有链接: 论坛上已抽出至少一条视频来源的链接."""
    NOT_FOUND = "not_found"
    """没找到: 搜索窗口走完 (默认 90 天) 仍没有视频链接."""


class SearchPhase(StrEnum):
    """待下载 / 没找到时, 论坛搜索的阶段."""

    LISTED = "listed"
    """只在下载列表里, 用户还没选「马上开始」或「加入定时任务」."""
    SCHEDULED = "scheduled"
    """已交给论坛追踪, 等定时任务 (或刚点的马上开始还在排队)."""
    SEARCHING = "searching"
    """论坛任务正在跑, 且这个番号已到期."""
    FINISHED = "finished"
    """搜索窗口走完 / 追踪已停."""


@dataclass(frozen=True, slots=True)
class DownloadView:
    number: str
    kind: str
    state: DownloadState
    phase: SearchPhase
    link_count: int
    """视频来源的链接条数 (不含外挂字幕文件; 几个帖子里的同一条只算一条, 同链接清单)."""
    has_subtitle_file: bool
    best_quality: ForumQuality | None
    """视频链接所在帖子标题里最高的清晰度; 没有链接或都没标记为 ``None``."""
    target_met: bool
    next_search_at: datetime | None
    last_searched_at: datetime | None


def _best_quality(facts: list[LinkFact]) -> ForumQuality | None:
    best: ForumQuality | None = None
    for fact in facts:
        if fact.source == ForumSource.SUBTITLE.value:
            continue
        quality = parse_quality(fact.title)
        if quality is ForumQuality.UNKNOWN:
            continue
        if best is None or quality_rank(quality) > quality_rank(best):
            best = quality
    return best


def describe(
    request: DownloadRow,
    tracking: TrackingRow | None,
    facts: list[LinkFact],
    cfg: ForumConfig,
    *,
    now: datetime,
    forum_running: bool,
) -> DownloadView:
    """一条进行中的请求现在的显示状态."""
    video = [f for f in facts if f.source != ForumSource.SUBTITLE.value]
    subtitle = any(f.source == ForumSource.SUBTITLE.value for f in facts)
    ended = (
        tracking is not None
        and not tracking.found
        and tracking.next_search_at is None
        and (tracking.last_searched_at is not None or tracking.last_result == RESULT_EXPIRED)
    )
    if video:
        state = DownloadState.HAS_LINKS
    elif ended:
        state = DownloadState.NOT_FOUND
    else:
        state = DownloadState.PENDING
    if request.search_mode != "scheduled" or tracking is None:
        phase = SearchPhase.LISTED
    elif ended or tracking.found:
        phase = SearchPhase.FINISHED
    elif forum_running and tracking.next_search_at is not None and tracking.next_search_at <= now:
        phase = SearchPhase.SEARCHING
    else:
        phase = SearchPhase.SCHEDULED
    return DownloadView(
        number=request.number,
        kind=request.kind,
        state=state,
        phase=phase,
        link_count=count_distinct(video),
        has_subtitle_file=subtitle,
        best_quality=_best_quality(facts),
        target_met=links_meet_target(facts, cfg),
        next_search_at=tracking.next_search_at if tracking is not None else None,
        last_searched_at=tracking.last_searched_at if tracking is not None else None,
    )
