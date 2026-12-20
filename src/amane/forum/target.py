"""追踪的停止条件 (纯函数): 找到的链接 / 片库里的视频是否已经「达到目标」.

目标由设置 ``forum.stop_min_quality`` (默认 1080P) 与 ``forum.stop_require_subtitle`` (默认要中文字幕) 定 (用户 12-19: 默认「有中文字幕 + 1080P 以上」, 可在设置里改):

- 论坛链接: 要有一条**视频来源**的链接 (磁力 / ed2k / 网盘, 不含外挂字幕文件) 所在帖子的标题清晰度不低于目标; 要字幕时还要「这个番号有外挂字幕文件」或
  视频帖标题标明中字 (外挂字幕与视频可以来自不同的帖子). 标题没有清晰度标记算未知, 不达标.
- 片库: 视频文件实测画面高度 (读不出时取清晰度档位) 不低于目标, 要字幕时有一个视频带中文字幕 (``MediaFile.has_subtitle``).
  达到目标的片自动停止追踪; 没达到的继续追 (升级用).
"""

from __future__ import annotations

import re
from typing import TYPE_CHECKING

from ..enums import ForumQuality, ForumSource
from .quality import parse_quality

if TYPE_CHECKING:
    from collections.abc import Iterable

    from ..config import ForumConfig
    from ..db.repos import LibraryInfo, LinkFact

_RANK: dict[ForumQuality, int] = {
    ForumQuality.Q8K_60FPS: 5,
    ForumQuality.Q8K: 5,
    ForumQuality.Q4K_60FPS: 4,
    ForumQuality.Q4K: 4,
    ForumQuality.Q1440P_60FPS: 3,
    ForumQuality.Q1440P: 3,
    ForumQuality.Q1080P_60FPS: 2,
    ForumQuality.Q1080P: 2,
    ForumQuality.Q720P_60FPS: 1,
    ForumQuality.Q720P: 1,
    ForumQuality.UNKNOWN: 0,
}

_HEIGHT_TIERS = ((4000, 5), (2000, 4), (1300, 3), (1000, 2), (700, 1))
_DEFINITION_RANK = {"8K": 5, "6K": 5, "5K": 4, "4K": 4, "1440P": 3, "1080P": 2, "720P": 1}

_SUBTITLE_MARK = re.compile(r"中文字幕|中字|内嵌字幕|內嵌字幕|简中|簡中|繁中|中文")
_NO_SUBTITLE_MARK = re.compile(r"无字幕|無字幕|无中字|無中字")


def quality_rank(quality: ForumQuality) -> int:
    """清晰度档位名次 (越大越清晰; 60 帧与同档相同, 未知为 0)."""
    return _RANK[quality]


def video_rank(height: int | None, definition: str | None) -> int:
    """片库视频的清晰度名次: 优先用实测画面高度, 读不出时取 ``MediaFile.definition`` 的档位."""
    if height:
        return next((rank for floor, rank in _HEIGHT_TIERS if height >= floor), 0)
    if definition:
        return _DEFINITION_RANK.get(definition.strip().upper(), 0)
    return 0


def title_has_subtitle(title: str) -> bool:
    return bool(_SUBTITLE_MARK.search(title)) and not _NO_SUBTITLE_MARK.search(title)


def links_meet_target(facts: Iterable[LinkFact], cfg: ForumConfig) -> bool:
    """这个番号已抽出的链接是否达到停止条件 (见模块说明)."""
    need = quality_rank(cfg.stop_min_quality)
    video_ok = False
    subtitle = False
    for fact in facts:
        if fact.source == ForumSource.SUBTITLE.value:
            subtitle = True
            continue
        if quality_rank(parse_quality(fact.title)) >= need:
            video_ok = True
            subtitle = subtitle or title_has_subtitle(fact.title)
    return video_ok and (subtitle or not cfg.stop_require_subtitle)


def library_meets_target(info: LibraryInfo | None, cfg: ForumConfig) -> bool:
    """片库里这部片 (有视频、没弃置) 是否已达到目标画质 / 字幕."""
    if info is None or not info.has_video or info.discarded:
        return False
    if video_rank(info.best_height, info.best_definition) < quality_rank(cfg.stop_min_quality):
        return False
    return info.has_subtitle or not cfg.stop_require_subtitle
