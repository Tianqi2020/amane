"""(fork) 从各来源组里挑一套剧照. 刮削与整理经 ``ResourceStore.acquire_extrafanart`` 走同一套.

- 版次与文件不同的组 (``other_edition``) 排最后的两种情形: 同版次的官方组、其余来源都一张大图也下不到时才用它们
  (在它们中间照下面同样的规则挑). 不然官方站的 AI 重制版整套会盖过非官方站的原版整套. 画面会改的版次
  (``EditionCompare.redrawn``, 如 AI 重制版) 一律让位: 重制版与本体构图相同, 比画面分不出来. 其余版次本机缓存里两边都有图时
  比前几张 (感知哈希, ``cover_hash``), 同一批画面 (如 MGS 特典版与 DVD 版的同一套剧照) 就不让位. 画面相同而同版次某组张数不少、图不小, 且张数更多或长边大到 1.2 倍时也让位
  (换过去没有损失; 张数按本机已有的算). 官方组之间张数、大小一样时文件版次的组在前 (其余来源按给定顺序).
- 库里现用的那组与挑出的是同一批画面时留用现用, 除非挑出的张数更多或长边大到 1.2 倍 (同封面「同一画面留用现用」).
  现用组按地址与现用重合多少认; 挑出的组重合不少于别的组时它就算现用, 不换.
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
from urllib.parse import urlsplit

import structlog

from ..crawlers.editions import image_cid
from ..utils.dmm_images import is_dmm_sample
from .cover_hash import hamming, read_cover
from .images import probe_oriented_size

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable

__all__ = [
    "OTHER_EDITION_MARK",
    "REDRAWN_EDITION",
    "SMALL_SAMPLE_SIDE",
    "EditionCompare",
    "is_fragment",
    "is_official",
    "needs_better",
    "other_edition_keys",
    "pick_still_set",
    "redrawn_edition_keys",
    "with_whole_sets",
]

logger = structlog.get_logger()

OTHER_EDITION_MARK = "_stills_other_edition"
"""库里 ``raw`` 快照上的内部标记: 这个站的剧照版次与文件不同 (聚合时的判定, 同 ``aggregate/stills_order`` 的 ``other_edition``);
刮削、整理与图片体检挑整套剧照时据此决定让不让位. 值为 ``REDRAWN_EDITION`` 时画面会改 (与文件版次之间有一个是重制版),
比不了画面也让位; 其余为 ``True``."""
REDRAWN_EDITION = "redrawn"

FRAGMENT_MAX = 2
"""一组只列这么多张以内、而别的组是整套时, 它只是片段."""
WHOLE_SET_MIN = 5
"""列到这么多张算整套."""
SMALL_SAMPLE_SIDE = 120
LARGER = 1.2
"""张数相同时, 长边大到这个倍数才换."""


@dataclass(frozen=True)
class EditionCompare:
    """版次不同的组要不要让位的判法. ``redrawn`` 是画面会改、一律让位的组, ``None`` = 没有区分 (比得出同一批画面就不让位, 比不了就让位);
    ``distance`` 是两张图的感知哈希汉明距离不超过它算同一画面, ``count`` 是各组拿前几张来比."""

    redrawn: Collection[str] | None = None
    distance: int = 10
    count: int = 3


_COVER = re.compile(r"\d(pl|ps)\.(jpg|jpeg|png|webp)$", re.IGNORECASE)


def _site(key: str) -> str:
    return key.split(":", 1)[0]


def is_official(key: str) -> bool:
    from ..aggregate.actor_merge import OFFICIAL_ACTOR_SITES  # 聚合层经下载器引到这里, 导入期不能互引

    return _site(key) in OFFICIAL_ACTOR_SITES


def other_edition_keys(raw: Mapping[str, object] | None) -> set[str]:
    """``raw`` 里带 ``OTHER_EDITION_MARK`` 的站键."""
    return {k for k, v in (raw or {}).items() if isinstance(v, Mapping) and v.get(OTHER_EDITION_MARK)}


def redrawn_edition_keys(raw: Mapping[str, object] | None) -> set[str]:
    """``raw`` 里画面会改的版次 (``OTHER_EDITION_MARK`` 的值为 ``REDRAWN_EDITION``) 的站键."""
    return {
        k for k, v in (raw or {}).items() if isinstance(v, Mapping) and v.get(OTHER_EDITION_MARK) == REDRAWN_EDITION
    }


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
    urls_by_site: Mapping[str, Sequence[str]],
    have: Collection[str],
    other_edition: Collection[str] = (),
    redrawn: Collection[str] | None = None,
) -> bool:
    """本机已有的 (``have``) 是否还够不上一套: 有官方组时看官方组里下到最多的够不够官方组列出的最多张数.

    版次与文件不同的组不抬高要求的张数; 其中画面不改的 (不在 ``redrawn`` 里, 缺省全算会改) 下到了同样算数."""
    redrawn = other_edition if redrawn is None else redrawn
    target = {k: v for k, v in urls_by_site.items() if k not in other_edition} or dict(urls_by_site)
    official = {k: v for k, v in target.items() if v and is_official(k)}
    if not official or all(is_fragment(v, target) for v in official.values()):
        official = {k: v for k, v in target.items() if v}
    if not official:
        return False
    held = [v for k, v in urls_by_site.items() if k in other_edition and k not in redrawn and is_official(k)]
    best = max(sum(u in have for u in listed(v)) for v in (*official.values(), *held))
    return best < max(len(listed(v)) for v in official.values())


async def _cached_hashes(urls: Sequence[str], known_path: Callable[[str], Awaitable[Path | None]]) -> list[int]:
    paths = [p for u in urls if (p := await known_path(u)) is not None]
    facts = await asyncio.to_thread(lambda: [read_cover(p) for p in paths])
    return [f.hashes[0] for f in facts if f is not None]


async def _same_stills(
    other: Sequence[str],
    own: Mapping[str, Sequence[str]],
    known_path: Callable[[str], Awaitable[Path | None]],
    compare: EditionCompare,
) -> bool | None:
    """``other`` 组的前几张与同版次的某一组是不是同一批画面 (过半能在那一组里找到); 缓存里比不了返回 ``None``.
    两站的顺序可能不同, 所以在对方缓存里的全部图中找; 只有对方下齐了还找不到才算不同."""
    sample = await _cached_hashes(listed(other)[: compare.count], known_path)
    if not sample:
        return None
    different = False
    for urls in own.values():
        all_urls = listed(urls)
        have = await _cached_hashes(all_urls, known_path)
        if not have:
            continue
        found = sum(min(hamming(one, two) for two in have) <= compare.distance for one in sample)
        if found * 2 > len(sample):
            return True
        different = different or len(have) == len(all_urls)
    return False if different else None


async def _size_of_set(urls: Sequence[str], known_path: Callable[[str], Awaitable[Path | None]]) -> tuple[int, float]:
    """一组列出的张数与本机缓存里的长边中位数 (量不出为 0)."""
    paths = [p for u in listed(urls) if (p := await known_path(u)) is not None]
    sides = await asyncio.to_thread(_sides, paths)
    return len(listed(urls)), median(sides) if sides else 0


async def _as_good(
    other: Sequence[str],
    own: Mapping[str, Sequence[str]],
    known_path: Callable[[str], Awaitable[Path | None]],
) -> bool:
    """同版次的某一组张数不少、图不小于 ``other``, 且张数更多或长边大到 ``LARGER`` 倍: 画面相同也可以换过去, 没有损失.
    同版次组的张数按本机已有的算 (列得多而下不到的顶替不了)."""
    count, side = await _size_of_set(other, known_path)
    for urls in own.values():
        _, size = await _size_of_set(urls, known_path)
        have = len([u for u in listed(urls) if await known_path(u) is not None])
        if side and have >= count and size >= side and (have > count or size >= side * LARGER):
            return True
    return False


async def _giving_way(
    urls_by_site: Mapping[str, Sequence[str]],
    other_edition: Collection[str],
    known_path: Callable[[str], Awaitable[Path | None]],
    compare: EditionCompare,
) -> set[str]:
    """版次不同的组里要排到最后的."""
    own = {k: v for k, v in urls_by_site.items() if k not in other_edition and v}
    later: set[str] = set()
    replaced = 0
    for key, urls in urls_by_site.items():
        if key not in other_edition:
            continue
        if compare.redrawn is not None and key in compare.redrawn:
            later.add(key)  # 重制版与本体构图相同, 比画面分不出来
            continue
        same = await _same_stills(urls, own, known_path, compare) if own else None
        if same is None:
            same = compare.redrawn is not None
        elif same and await _as_good(urls, own, known_path):
            same = False
            replaced = max(replaced, len(listed(urls)))
        if not same:
            later.add(key)
        else:
            logger.debug("stills of another edition show the same pictures", site=key)
    # 有组因同版次的能完全顶替而让位时, 张数比它少的别版次组不能顺势胜出 (否则换过去反而少了)
    later |= {k for k in other_edition if (urls := urls_by_site.get(k)) and len(listed(urls)) < replaced}
    return later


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
    compare: EditionCompare | None = None,
    current: Sequence[str] = (),
) -> tuple[str | None, list[Path]]:
    """``download(组, 地址)`` 下一组, 返回 ``(下到的文件, 是否一张不缺)``; ``known_path`` 查本机已有的图. 返回选中的组与文件.
    ``other_edition`` 是版次与文件不同的组, 让不让位按 ``compare`` 判 (见 ``_giving_way``). ``current`` 是库里现用那组的地址:
    挑出的与它是同一批画面而没有明显更好时留用现用 (见 ``_kept_current``)."""
    compare = compare or EditionCompare()
    giving = await _giving_way(urls_by_site, other_edition, known_path, compare)
    own = {k: v for k, v in urls_by_site.items() if k not in giving}
    best = await _pick(own, [k for k in priority if k in own], download, known_path, other_edition)
    later = {k: v for k, v in urls_by_site.items() if k in giving}
    if later and (best is None or not best.count):
        other = await _pick(later, [k for k in priority if k in later], download, known_path)
        if other is not None and other.beats(best):
            logger.info("stills of another edition used, none from the file's edition", site=other.key)
            best = other
    if current and best is not None and best.count:
        ordered = sorted(priority, key=lambda k: k in other_edition)  # 现用地址重合一样多时认文件版次那组
        # 现用的是让了位的重制版那套时不留用
        stale = set(compare.redrawn or ()) & set(other_edition) if best.key not in other_edition else set()
        ordered = [k for k in ordered if k not in stale]
        kept = await _kept_current(current, best, urls_by_site, ordered, download, known_path, compare)
        best = kept or best
    return (best.key, best.paths) if best is not None else (None, [])


async def _kept_current(
    current: Sequence[str],
    best: _Got,
    urls_by_site: Mapping[str, Sequence[str]],
    priority: Sequence[str],
    download: Callable[[str, list[str]], Awaitable[tuple[list[Path], bool]]],
    known_path: Callable[[str], Awaitable[Path | None]],
    compare: EditionCompare,
) -> _Got | None:
    """现用那组 (``priority`` 里与 ``current`` 地址重合最多的组) 该不该留下: 与挑出的 ``best`` 是同一批画面, 而 ``best``
    张数没有更多、长边也没大到 ``LARGER`` 倍. 画面不同或比不了 (含重制版让位后比出画面不同的) 不留. 不该留返回 ``None``.
    ``best`` 与现用的重合不少于那组时 (几组列着同样的地址) 它本身就是现用的文件, 不换."""
    wanted = set(listed(current))
    overlap = {k: len(wanted & set(listed(urls_by_site.get(k, ())))) for k in priority}
    key = max(overlap, key=lambda k: overlap[k], default=None)
    if key is None or not overlap[key] or overlap.get(best.key, 0) >= overlap[key]:
        return None
    held = await _attempt(key, urls_by_site[key], download)
    if not held.count or best.count > held.count or (held.side > 0 and best.side >= held.side * LARGER):
        return None
    if not await _same_stills(urls_by_site[key], {best.key: urls_by_site[best.key]}, known_path, compare):
        return None
    logger.info("current stills kept, same pictures and not clearly better", site=key, over=best.key)
    return held


def _own_dmm_large(url: str, products: Collection[str]) -> bool:
    host = urlsplit(url).hostname or ""
    return host.endswith(".dmm.co.jp") and not is_dmm_sample(url) and image_cid(url) in products


async def _attempt(
    key: str, urls: Sequence[str], download: Callable[[str, list[str]], Awaitable[tuple[list[Path], bool]]]
) -> _Got:
    paths, complete = await download(key, list(urls))
    sides = await asyncio.to_thread(_sides, paths)
    small = sum(side <= SMALL_SAMPLE_SIDE for side in sides)
    big = [side for side in sides if side > SMALL_SAMPLE_SIDE]
    return _Got(key, paths, len(set(paths)) - small, median(big) if big else 0, complete)


async def _pick(
    urls_by_site: Mapping[str, Sequence[str]],
    priority: Sequence[str],
    download: Callable[[str, list[str]], Awaitable[tuple[list[Path], bool]]],
    known_path: Callable[[str], Awaitable[Path | None]],
    other_edition: Collection[str] = (),
) -> _Got | None:
    keys = [k for k in priority if urls_by_site.get(k)]
    official = [k for k in keys if is_official(k)]
    others = sorted((k for k in keys if not is_official(k)), key=lambda k: _site(k) == "javdb")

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
    for key in sorted(
        official,  # 张数、规格一样时文件版次的组在前
        key=lambda k: (-len(listed(urls_by_site[k])), -specs[k], k in other_edition, official.index(k)),
    ):
        if best is not None and best.count:
            count = len(listed(urls_by_site[key]))
            larger = best.side > 0 and specs[key] >= best.side * LARGER
            if not (count > best.count or (count == best.count and larger)):
                continue
        got = await _attempt(key, urls_by_site[key], download)
        if got.beats(best):
            if best is not None and got.side < best.side:
                logger.info("stills set with more images but smaller ones chosen", site=got.key, other=best.key)
            best = got

    if best is None or not best.count or is_fragment(urls_by_site[best.key], urls_by_site):
        fallback: _Got | None = None
        for key in others:
            if best is not None and best.count and len(listed(urls_by_site[key])) < WHOLE_SET_MIN:
                continue
            got = await _attempt(key, urls_by_site[key], download)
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
    elif official and best.count < (most := max(len(listed(urls_by_site[k])) for k in official)):
        # (fork) 选中的官方组张数少于别的官方站列出的 (那些只有下不到大图的小样): 再试别的站列的 DMM 自家服务器大图,
        # 只认与官方站同一商品编号的地址 (QBD-001: 官网 6 张, 兜底快照列着 DMM 的 40 张).
        products = {cid for k in official for u in listed(urls_by_site[k]) if (cid := image_cid(u))}
        for key in others:
            urls = listed(urls_by_site[key])
            if len(urls) < most or not all(_own_dmm_large(u, products) for u in urls):
                continue
            got = await _attempt(key, urls_by_site[key], download)
            if got.count >= most and got.side >= best.side:
                logger.info("stills taken from dmm files listed by a fallback site", site=got.key, over=best.key)
                return got
    return best
