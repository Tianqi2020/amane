"""(fork) 从各来源组里挑一套剧照. 刮削与整理经 ``ResourceStore.acquire_extrafanart`` 走同一套.

- 版次与文件不同的组 (``other_edition``, 同 ``aggregate/stills_order``) 一律最后: 同版次的官方组、其余来源都一张大图也下不到时
  才用它们 (在它们中间照下面同样的规则挑). 不然官方站的 AI 重制版整套会盖过非官方站的原版整套.
- 官方组优先 (发行方、它的镜像、核对品番的片商官网与商城). 官方组之间先比能下到的张数, 再比大小, 再按给定顺序:
  另一官方组列出的张数比现在选中的实际下到的多, 就去试它; 张数可能相同而对方的长边已知大 20% 以上的也试.
  超时、限流不算下架, 所以没下齐的组挡不住别的组.
- 官方组一张都下不到, 或只有一两张而别的组列着整套时, 才用其余来源: 某组一张不缺就停, 否则取下到最多的; javdb 排最后.
- 张数不算封面图、同一张图; 120 像素的小样图不算下到 (什么大图都没有时才用它).
- 大小只用本机已有的文件和固定规格 (DMM 小样图 120), 不为比较另外下载. 没选中的组地址仍留在库里.
"""

from __future__ import annotations

import asyncio
import re
from collections.abc import Collection, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from statistics import median
from typing import TYPE_CHECKING

import structlog

from ..utils.dmm_images import is_dmm_sample
from .images import probe_oriented_size

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable

__all__ = [
    "OTHER_EDITION_MARK",
    "SMALL_SAMPLE_SIDE",
    "is_fragment",
    "is_official",
    "needs_better",
    "other_edition_keys",
    "pick_still_set",
    "with_whole_sets",
]

logger = structlog.get_logger()

OTHER_EDITION_MARK = "_stills_other_edition"
"""库里 ``raw`` 快照上的内部标记: 这个站的剧照版次与文件不同 (聚合时的判定, 同 ``aggregate/stills_order`` 的 ``other_edition``);
刮削、整理与图片体检挑整套剧照时据此把它排到最后."""

FRAGMENT_MAX = 2
"""一组只列这么多张以内、而别的组是整套时, 它只是片段."""
WHOLE_SET_MIN = 5
"""列到这么多张算整套."""
SMALL_SAMPLE_SIDE = 120
LARGER = 1.2
"""张数相同时, 长边大到这个倍数才换."""

_COVER = re.compile(r"\d(pl|ps)\.(jpg|jpeg|png|webp)$", re.IGNORECASE)


def _site(key: str) -> str:
    return key.split(":", 1)[0]


def is_official(key: str) -> bool:
    from ..aggregate.actor_merge import OFFICIAL_ACTOR_SITES  # 聚合层经下载器引到这里, 导入期不能互引

    return _site(key) in OFFICIAL_ACTOR_SITES


def other_edition_keys(raw: Mapping[str, object] | None) -> set[str]:
    """``raw`` 里带 ``OTHER_EDITION_MARK`` 的站键."""
    return {k for k, v in (raw or {}).items() if isinstance(v, Mapping) and v.get(OTHER_EDITION_MARK)}


def listed(urls: Sequence[str]) -> list[str]:
    """这一组算张数的地址: 去重, 去掉封面图."""
    return [u for u in dict.fromkeys(urls) if not _COVER.search(u.split("?", 1)[0])]


def is_fragment(urls: Sequence[str], urls_by_site: Mapping[str, Sequence[str]]) -> bool:
    """这一组只有一两张, 而别的组列着整套."""
    most = max((len(listed(v)) for v in urls_by_site.values()), default=0)
    return len(listed(urls)) <= FRAGMENT_MAX and most >= WHOLE_SET_MIN


def with_whole_sets(urls_by_site: dict[str, list[str]], priority: list[str]) -> list[str]:
    """``priority`` 里的组全是片段时, 把整套的组接在后面 (整理时兜底来源的组原本留到最后, 这里让它们参与挑选)."""
    if not priority or not all(is_fragment(urls_by_site.get(key, []), urls_by_site) for key in priority):
        return priority
    return [*priority, *(k for k, v in urls_by_site.items() if k not in priority and len(listed(v)) >= WHOLE_SET_MIN)]


def needs_better(
    urls_by_site: Mapping[str, Sequence[str]], have: Collection[str], other_edition: Collection[str] = ()
) -> bool:
    """本机已有的 (``have``) 是否还够不上一套: 有官方组时看官方组里下到最多的够不够官方组列出的最多张数."""
    urls_by_site = {k: v for k, v in urls_by_site.items() if k not in other_edition} or urls_by_site
    pool = {k: v for k, v in urls_by_site.items() if v and is_official(k)}
    if not pool or all(is_fragment(v, urls_by_site) for v in pool.values()):
        pool = {k: v for k, v in urls_by_site.items() if v}
    if not pool:
        return False
    best = max(sum(u in have for u in listed(v)) for v in pool.values())
    return best < max(len(listed(v)) for v in pool.values())


@dataclass
class _Got:
    key: str
    paths: list[Path]
    count: int
    """下到的张数 (小样图不算)."""
    side: float
    """长边中位数; 量不出为 0."""
    complete: bool

    def beats(self, other: _Got | None) -> bool:
        if other is None:
            return bool(self.paths)
        if self.count != other.count:
            return self.count > other.count
        if self.count == 0:
            return bool(self.paths) and not other.paths
        return other.side > 0 and self.side >= other.side * LARGER


def _sides(paths: Sequence[Path]) -> list[int]:
    return [max(size) for path in paths if (size := probe_oriented_size(path)) is not None]


async def pick_still_set(
    urls_by_site: Mapping[str, Sequence[str]],
    priority: Sequence[str],
    download: Callable[[str, list[str]], Awaitable[tuple[list[Path], bool]]],
    known_path: Callable[[str], Awaitable[Path | None]],
    *,
    other_edition: Collection[str] = (),
) -> tuple[str | None, list[Path]]:
    """``download(组, 地址)`` 下一组, 返回 ``(下到的文件, 是否一张不缺)``; ``known_path`` 查本机已有的图. 返回选中的组与文件.
    ``other_edition`` 是版次与文件不同的组."""
    own = {k: v for k, v in urls_by_site.items() if k not in other_edition}
    best = await _pick(own, [k for k in priority if k in own], download, known_path)
    later = {k: v for k, v in urls_by_site.items() if k in other_edition}
    if later and (best is None or not best.count):
        other = await _pick(later, [k for k in priority if k in later], download, known_path)
        if other is not None and other.beats(best):
            logger.info("stills of another edition used, none from the file's edition", site=other.key)
            best = other
    return (best.key, best.paths) if best is not None else (None, [])


async def _pick(
    urls_by_site: Mapping[str, Sequence[str]],
    priority: Sequence[str],
    download: Callable[[str, list[str]], Awaitable[tuple[list[Path], bool]]],
    known_path: Callable[[str], Awaitable[Path | None]],
) -> _Got | None:
    keys = [k for k in priority if urls_by_site.get(k)]
    official = [k for k in keys if is_official(k)]
    others = sorted((k for k in keys if not is_official(k)), key=lambda k: _site(k) == "javdb")

    async def attempt(key: str) -> _Got:
        urls = list(urls_by_site[key])
        paths, complete = await download(key, urls)
        sides = await asyncio.to_thread(_sides, paths)
        small = sum(side <= SMALL_SAMPLE_SIDE for side in sides)
        big = [side for side in sides if side > SMALL_SAMPLE_SIDE]
        return _Got(key, paths, len(set(paths)) - small, median(big) if big else 0, complete)

    async def spec_side(key: str) -> float:
        """没下过这组时它的图有多大: 固定规格或本机已有的文件; 不知道返回 0."""
        urls = listed(urls_by_site[key])
        if urls and all(is_dmm_sample(u) for u in urls):
            return SMALL_SAMPLE_SIDE
        paths = [p for u in urls[:3] if (p := await known_path(u)) is not None]
        sides = await asyncio.to_thread(_sides, paths)
        return median(sides) if sides else 0

    best: _Got | None = None
    specs = {key: await spec_side(key) for key in official}
    for key in sorted(official, key=lambda k: (-len(listed(urls_by_site[k])), -specs[k], official.index(k))):
        if best is not None and best.count:
            count = len(listed(urls_by_site[key]))
            larger = best.side > 0 and specs[key] >= best.side * LARGER
            if not (count > best.count or (count == best.count and larger)):
                continue
        got = await attempt(key)
        if got.beats(best):
            if best is not None and got.side < best.side:
                logger.info("stills set with more images but smaller ones chosen", site=got.key, other=best.key)
            best = got

    if best is None or not best.count or is_fragment(urls_by_site[best.key], urls_by_site):
        fallback: _Got | None = None
        for key in others:
            if best is not None and best.count and len(listed(urls_by_site[key])) < WHOLE_SET_MIN:
                continue
            got = await attempt(key)
            if got.beats(fallback):
                fallback = got
            if got.paths and got.complete and not is_fragment(urls_by_site[key], urls_by_site):
                break
        if fallback is not None and fallback.beats(best):
            if official:
                logger.info(
                    "stills taken from a fallback site, official sites tried", site=fallback.key, tried=official
                )
            best = fallback
    return best
