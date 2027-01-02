"""封面的横竖类别与主选提前 (本 fork 新增, 见 docs/dev/lineage.md「封面横竖」).

- 类别按宽高比分三类: 竖 (< ``PORTRAIT_MAX``)、方 (``PORTRAIT_MAX`` ~ ``LANDSCAPE_MIN``)、横 (> ``LANDSCAPE_MIN``).
  封面核对 (``handlers/cover_review``) 只在同类图之间比较距离: 竖图与横图的构图不同, 比出来的距离没有意义.
- fanart 主选 (``thumb_urls[0]``) 应是横图: 拼好候选后首张是竖图, 而后面有横图, 就把第一张横图提到最前 (``lift_landscape``).
  只在已经进了候选表的图之间重排: 竖图不删、横图之间保持原来的站点顺序、比例被换掉的 (``excluded``) 不提;
  取不到尺寸的图不动. 尺寸只取资源缓存里已有的文件, 不联网 (``cached_sizes``).
- 有横图时竖图不当封套 (``arrange_cover``); 一张横版 / 方形封套都没拿到时, 物化最后用海报那张大竖图当封套
  (``usable_portrait``, 优先级最低, 兜底回合照样找横版; 以后有了横版即换掉). 具体: 有横图就用横图 (降级站 / 比例被换掉 / 带水印的只在没有别的横图时才用);
  一张横图都没有时竖图从封套候选里去掉 (方图与取不到尺寸的照旧留着), 改当海报: 取最大的一张,
  长边不到 ``PORTRAIT_MIN_LONG_SIDE`` 的不用.
- 横图分两档: DVD 封套比例 (``DVD_JACKET_MIN`` ~ ``DVD_JACKET_MAX``) 排在 16:9 这类更宽的前面, 同档保持站点顺序.
  首张更宽而后面有 DVD 封套 (不是降级站 / 比例被换掉 / 带水印的) 时换成它.
- 封套扫描图可能只在 DMM 剧照首张 (``sample_jacket``): DMM 把封面位 (``pl``) 换成只有正面的图后, 完整封套仍是 jp-1.
  一张横版封套候选都没有 (或首张比 DVD 封套宽, 如 16:9) 时, 剧照首张是 DVD 封套比例、且正面与本片某张竖版封面是同一幅画的, 当封套用 (比例相符的普通剧照也很多,
  只看比例不认). 借到的照常再比版次官网 / DUGA 的大图.
- mgstage 宣传横幅不当封套 (``is_promo_banner``): 那是「片商标志 + 小封面」拼成的图, 比例与尺寸像 16:9 横图, 不能当封套.
  它不被提前; 首张触发重排 (首张是横幅、竖图或更宽的图) 时从封套候选里去掉, 只剩它时按没有横图处理 (没有别的图时也不用它).
  首张本来就是合用的封套时不重排, 排在后面的横幅仍留在列表里, 不影响封面.
- 高清大图排同档最前 (``hd_first``): 高清图床 (DMM 的 aws、DUGA) 上长边大于同档 DMM 普通图、且不小于同档原来排第一那张的,
  排到同一档的最前面 (换上的图不能比现在用的小). 只比尺寸: 不论原来排第一的那张来自哪个站.
  现在排第一的是标准 DVD 封套 (宽高比与 ``STANDARD_JACKET`` 相近) 时, 高清图的正面要与它是同一幅画才换
  (``duga_cover.same_front``; 高清的那张有时只是封底, 或是另一幅封面). 现用的本来就不是标准封套时照旧只比尺寸.
  首张是 DMM 配信版封套 (``/digital/``) 而同档的 DMM DVD 封套 (``/mono/``) 正面都与它不同时, 换回最大的 DVD 封套 (DVD 封套优先).
  档之间的先后不变 (只有 16:9 是高清、DMM 普通图有 DVD 封套时仍用 DVD 封套, 见 ``HD_BEATS_DVD_TIER``).
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable, Collection, Mapping, Sequence
from dataclasses import dataclass
from enum import StrEnum
from typing import TYPE_CHECKING
from urllib.parse import urlsplit

from ..crawlers.sites.dmm_cdn import PICS_CDN
from .cover_check import JACKET_RATIO_MAX
from .cover_ratio import short_hash
from .cover_watermark import is_watermarked_url
from .duga_cover import NEAR_FRONT, SAME_FRONT, clearly_larger, front_correlation, same_front, same_shape
from .images import probe_oriented_size
from .placeholders import extrafanart_kind
from .resource_store import META_PLACEHOLDER, RESOURCE_URL_PREFIX, internal_url_hash

if TYPE_CHECKING:
    from ..net.http import WebClient
    from .placeholders import SizePolicy
    from .resource_store import ResourceStore

PORTRAIT_MAX = 0.9
"""宽高比低于它的图是竖图 (封面正面约 0.7)."""
LANDSCAPE_MIN = 1.1
"""宽高比高于它的图是横图 (封套约 1.33 ~ 1.5, 16:9 约 1.78); 两者之间是方图 (如 1000x1000)."""

PORTRAIT_MIN_LONG_SIDE = 800
"""(fork) 长边不到这么多像素的竖图不当封面也不当封套. 是本 fork 定的门槛, 取自现有检查脚本「封面图宽度不到 800 像素」的口径."""

DVD_JACKET_MIN = 1.3
DVD_JACKET_MAX = JACKET_RATIO_MAX
"""(fork) DVD 封套比例的宽高比范围, 本 fork 定: 上限 1.61 取自用户认可 800x499 (1.603) 是完整封套; 更宽的 (16:9 约 1.78)
也能当封套, 但排在 DVD 封套后面."""

PROMO_BANNER_HOST = "image.mgstage.com"
PROMO_BANNER_MARK = "/pb_e_"
PROMO_BANNER_SIZE = (840, 472)
"""(fork) 宣传横幅的地址规则: 看图确认过这个图床上文件名含 ``/pb_e_`` 且正好 840x472 的图是宣传横幅, 不是封套.
只按地址或只按尺寸都不认 (同一前缀也有别的尺寸的图)."""

HD_HOSTS = ("awsimgsrc.dmm.co.jp", "pic.duga.jp")
"""(fork) 给高清大图的图床. 是不是「高清大图」按尺寸比: 长边大于同档的 DMM 普通图 (pics.dmm.co.jp) 才算, 不认固定分辨率;
同档没有 DMM 普通图时无从比, 保持原顺序."""
DMM_IMAGE_HOSTS = ("awsimgsrc.dmm.co.jp", "pics.dmm.co.jp")
HD_BEATS_DVD_TIER = False
"""(fork) 只有 16:9 是高清大图、而 DVD 封套只有普通尺寸时谁当封套: ``False`` = DVD 封套 (现在的默认), ``True`` = 高清 16:9.
这个取舍只在 ``arrange_cover`` 里读这一处."""

STANDARD_JACKET = (800, 538)
"""(fork) 标准 DVD 封套的尺寸, ``hd_first`` 按它的宽高比认现用图是不是「背面 + 书脊 + 正面」的完整封套."""

Size = tuple[int, int]


class Orientation(StrEnum):
    PORTRAIT = "portrait"
    SQUARE = "square"
    LANDSCAPE = "landscape"


def orientation_of(size: Size | None) -> Orientation | None:
    """宽高比定类别; 尺寸未知或非正返回 ``None``."""
    if size is None or size[0] <= 0 or size[1] <= 0:
        return None
    ratio = size[0] / size[1]
    if ratio < PORTRAIT_MAX:
        return Orientation.PORTRAIT
    if ratio > LANDSCAPE_MIN:
        return Orientation.LANDSCAPE
    return Orientation.SQUARE


def comparable(a: Size | None, b: Size | None) -> bool:
    """两张图是同一类别 (任一尺寸未知时不算同类)."""
    first, second = orientation_of(a), orientation_of(b)
    return first is not None and first is second


def is_dvd_jacket(size: Size | None) -> bool:
    return size is not None and size[1] > 0 and DVD_JACKET_MIN <= size[0] / size[1] <= DVD_JACKET_MAX


def is_wider_than_jacket(size: Size | None) -> bool:
    return size is not None and size[1] > 0 and size[0] / size[1] > DVD_JACKET_MAX


HD_COMPARE_VERSION = 1
"""高清图 / DVD 封套取舍规则的版本, 算进取舍记录的摘要 (``lineage/image_drift.hd_digest``). 改了判断就加一, 存量记录随之重比."""


def is_promo_banner(url: str, size: Size | None) -> bool:
    parts = urlsplit(url)
    return parts.hostname == PROMO_BANNER_HOST and PROMO_BANNER_MARK in parts.path and size == PROMO_BANNER_SIZE


def is_hd_host(url: str) -> bool:
    return (urlsplit(url).hostname or "") in HD_HOSTS


def is_dmm_normal(url: str) -> bool:
    return url.startswith(f"{PICS_CDN}/")


def _is_dmm_path(url: str, part: str) -> bool:
    parts = urlsplit(url)
    return (parts.hostname or "") in DMM_IMAGE_HOSTS and part in parts.path


def is_dmm_digital(url: str) -> bool:
    """DMM 配信版 (``/digital/``) 的图."""
    return _is_dmm_path(url, "/digital/")


def is_dmm_dvd(url: str) -> bool:
    """DMM DVD 商品 (``/mono/``) 的图, 普通尺寸 (pics) 与高清 (aws) 都算."""
    return _is_dmm_path(url, "/mono/")


def digital_over_dvd_possible(urls: Sequence[str]) -> bool:
    """首张是配信版图而候选里有 DVD 商品图 (``_dvd_over_digital`` 要比尺寸与正面)."""
    return bool(urls) and is_dmm_digital(urls[0]) and any(map(is_dmm_dvd, urls[1:]))


def hd_cover_group(urls: Sequence[str], cached: Collection[str]) -> str | None:
    """(fork) 这组封面网址 (首个是现用封面) 要不要做高清取舍: ``offline`` 要比的图都在缓存里; ``download`` 得联网下载才知道换不换;
    ``None`` 不用做 —— 没有可比的, 或现用已经是高清图、另外的高清图还没下过 (高清图之间不改先后, 下了也换不掉; Q543).

    挑重做对象 (``rule_targets.split_hd_cover_films``) 与判「没取舍过」(``settled_hd_covers`` -> ``image_drift``) 共用这一处."""
    if not urls:
        return None
    dvd = digital_over_dvd_possible(urls)
    if not ((any(map(is_hd_host, urls)) and any(map(is_dmm_normal, urls))) or dvd):
        return None
    if all(url in cached for url in urls if is_hd_host(url) or (dvd and is_dmm_dvd(url))):
        return "offline"
    return "download" if dvd or not is_hd_host(urls[0]) else None


class Tier(StrEnum):
    """高清比较与排序的「同一档」."""

    JACKET = "jacket"
    """横图里不比 DVD 封套宽的."""
    WIDE = "wide"
    SQUARE = "square"
    PORTRAIT = "portrait"


def tier_of(size: Size | None) -> Tier | None:
    match orientation_of(size):
        case Orientation.PORTRAIT:
            return Tier.PORTRAIT
        case Orientation.SQUARE:
            return Tier.SQUARE
        case Orientation.LANDSCAPE:
            return Tier.WIDE if is_wider_than_jacket(size) else Tier.JACKET
        case _:
            return None


def _normal_long_sides(urls: Sequence[str], sizes: Mapping[str, Size | None]) -> dict[Tier, int]:
    out: dict[Tier, int] = {}
    for url in urls:
        size = sizes.get(url)
        if size is not None and is_dmm_normal(url) and (tier := tier_of(size)) is not None:
            out[tier] = max(out.get(tier, 0), *size)
    return out


def hd_first(
    urls: Sequence[str],
    sizes: Mapping[str, Size | None],
    *,
    excluded: Collection[str] = (),
    normal_long: Mapping[Tier, int] | None = None,
    same_picture: Callable[[str, str], bool] | None = None,
    jacket_tolerance: float = 0.03,
) -> list[str]:
    """每一档里把高清大图 (见 ``HD_HOSTS``) 排到该档最前, 其余保持原顺序; 各档占的位置不变, 尺寸未知的不动.

    提前的图长边还要不小于这一档原来排第一的那张 (``excluded`` 与宣传横幅不算「第一张」).

    ``excluded`` 里的不提前; ``normal_long`` 补上没进候选表的 DMM 普通图的长边 (入口丢掉的 147x200 预览图).

    现在排第一的是标准封套 (宽高比与 ``STANDARD_JACKET`` 相差不超过 ``jacket_tolerance``, 即设置 ``cover_ratio_tolerance``) 时, 换上的高清图还要让 ``same_picture(现用, 高清)`` 为真 (不给时不比)."""
    normal = _normal_long_sides(urls, sizes)
    for tier, long_side in (normal_long or {}).items():
        normal[tier] = max(normal.get(tier, 0), long_side)
    tiers = [tier_of(sizes.get(u)) for u in urls]
    out = list(urls)
    for tier in normal:
        slots = [i for i, t in enumerate(tiers) if t is tier]
        members = [urls[i] for i in slots]
        front, current = next(
            ((u, s) for u in members if u not in excluded and (s := sizes.get(u)) and not is_promo_banner(u, s)),
            (None, None),
        )
        floor = max(current) if current else 0  # 现在排第一的那张: 换上的不能比它小
        hd = [
            u
            for u in members
            if is_hd_host(u)
            and u not in excluded
            and (size := sizes.get(u)) is not None
            and max(size) > normal[tier]
            and max(size) >= floor
            and _same_image(front, current, u, same_picture, jacket_tolerance)
        ]
        for i, url in zip(slots, [*hd, *(u for u in members if u not in hd)], strict=True):
            out[i] = url
    return _dvd_over_digital(out, sizes, excluded, same_picture)


def _dvd_over_digital(
    urls: list[str],
    sizes: Mapping[str, Size | None],
    excluded: Collection[str],
    same_picture: Callable[[str, str], bool] | None,
) -> list[str]:
    """(fork) DVD 封套优先于配信版: 首张是 DMM 配信版封套, 同档 DMM DVD 封套的正面都与它不是同一幅画时, 把最大的 DVD 封套
    (一样大时高清的在前) 提到最前. 有一张正面相同的就不动 (配信版只是它的另一个尺寸)."""
    if same_picture is None or not digital_over_dvd_possible(urls):
        return urls
    front = urls[0]
    if front in excluded or tier_of(sizes.get(front)) is not Tier.JACKET:
        return urls
    dvd = [u for u in urls[1:] if is_dmm_dvd(u) and u not in excluded and tier_of(sizes.get(u)) is Tier.JACKET]
    if not dvd or any(same_picture(front, u) for u in dvd):
        return urls
    best = max(dvd, key=lambda u: (max(sizes[u] or (0, 0)), is_hd_host(u)))
    return [best, *(u for u in urls if u != best)]


def _same_image(
    front: str | None,
    current: Size | None,
    url: str,
    same_picture: Callable[[str, str], bool] | None,
    jacket_tolerance: float,
) -> bool:
    """高清图 ``url`` 能不能换掉现在排第一的 ``front``."""
    if same_picture is None or front is None or current is None or url == front:
        return True
    return not same_shape(current, STANDARD_JACKET, tolerance=jacket_tolerance) or same_picture(front, url)


def _hd_wide_over_dvd(urls: Sequence[str], sizes: Mapping[str, Size | None], excluded: Collection[str]) -> Lift | None:
    """``HD_BEATS_DVD_TIER`` 打开时: 首张是 DVD 封套而有比它清晰的高清 16:9, 返回那张."""
    front_size = sizes.get(urls[0]) if urls else None
    if front_size is None or tier_of(front_size) is not Tier.JACKET or is_hd_host(urls[0]):
        return None
    for index, url in enumerate(urls[1:], start=1):
        size = sizes.get(url)
        if url in excluded or size is None or tier_of(size) is not Tier.WIDE:
            continue
        if is_hd_host(url) and max(size) > max(front_size):
            return Lift(url=url, front=urls[0], index=index, size=size, front_size=front_size)
    return None


@dataclass(frozen=True)
class Lift:
    """一次主选提前: 把 ``url`` (原第 ``index`` 张) 提到最前, 代替首张 ``front`` (竖图, 或比 DVD 封套宽的图)."""

    url: str
    front: str
    index: int
    size: Size
    front_size: Size


def find_lift(urls: Sequence[str], sizes: Mapping[str, Size | None], excluded: Collection[str] = ()) -> Lift | None:
    """首张是竖图且后面有横图时返回要提前的那张 (第一张 DVD 封套比例的, 没有才是第一张横图);
    无需调整 / 拿不到首张尺寸 / 没有可提的返回 ``None``."""
    if len(urls) < 2:
        return None
    front = urls[0]
    front_size = sizes.get(front)
    if orientation_of(front_size) is not Orientation.PORTRAIT or front_size is None:
        return None
    wider: Lift | None = None
    for index, url in enumerate(urls[1:], start=1):
        size = sizes.get(url)
        if url in excluded or size is None or orientation_of(size) is not Orientation.LANDSCAPE:
            continue
        if is_promo_banner(url, size):
            continue
        lift = Lift(url=url, front=front, index=index, size=size, front_size=front_size)
        if is_dvd_jacket(size):
            return lift
        wider = wider or lift
    return wider


def find_jacket_over_wide(
    urls: Sequence[str], sizes: Mapping[str, Size | None], excluded: Collection[str] = ()
) -> Lift | None:
    """首张比 DVD 封套宽 (16:9 一类) 而后面有 DVD 封套时返回第一张 DVD 封套."""
    front_size = sizes.get(urls[0]) if urls else None
    if front_size is None or not is_wider_than_jacket(front_size):
        return None
    for index, url in enumerate(urls[1:], start=1):
        size = sizes.get(url)
        if url not in excluded and size is not None and is_dvd_jacket(size):
            return Lift(url=url, front=urls[0], index=index, size=size, front_size=front_size)
    return None


def lift_landscape(
    urls: Sequence[str], sizes: Mapping[str, Size | None], excluded: Collection[str] = ()
) -> tuple[list[str], Lift | None]:
    """按 ``find_lift`` 重排: 提前的那张放首位, 其余保持原来的相对顺序; 不需要调整时原样返回."""
    lift = find_lift(urls, sizes, excluded)
    if lift is None:
        return list(urls), None
    return [lift.url, *(u for u in urls if u != lift.url)], lift


def is_small_portrait(size: Size | None) -> bool:
    return orientation_of(size) is Orientation.PORTRAIT and size is not None and max(size) < PORTRAIT_MIN_LONG_SIDE


async def has_real_poster(store: ResourceStore, posters: Sequence[str]) -> bool:
    """(fork) 首张海报确实下到了 (缓存里读得出尺寸) 而且不是小竖图. 一时没下到的候选网址不算有海报."""
    if not posters:
        return False
    size = (await cached_sizes(store, posters[:1]))[posters[0]]
    return size is not None and not is_small_portrait(size)


async def usable_portrait(store: ResourceStore, posters: Sequence[str]) -> bool:
    """(fork, 清单 A-10) 首张海报能当兜底封套: 缓存里的大竖图, 不带水印、不是占位图或判定不采用的."""
    if not posters:
        return False
    url = posters[0]
    size = (await cached_sizes(store, [url]))[url]
    return (
        orientation_of(size) is Orientation.PORTRAIT
        and not is_small_portrait(size)
        and not is_watermarked_url(url)
        and not store.not_adopted(url)
        and not await placeholder_urls(store, [url])
    )


def pick_portrait(urls: Sequence[str], sizes: Mapping[str, Size | None], barred: Collection[str] = ()) -> str | None:
    """够大的竖图里像素最多的那张 (一样大取靠前的); ``barred`` 里的只在没有别的可选时才用; 没有够大的返回 ``None``."""
    usable = [
        (u, size)
        for u in dict.fromkeys(urls)
        if (size := sizes.get(u)) is not None
        and orientation_of(size) is Orientation.PORTRAIT
        and not is_small_portrait(size)
    ]
    pool = [item for item in usable if item[0] not in barred] or usable
    return max(pool, key=lambda item: item[1][0] * item[1][1])[0] if pool else None


@dataclass(frozen=True)
class CoverArrangement:
    """``arrange_cover`` 的结果."""

    thumbs: list[str]
    lift: Lift | None
    posters: list[str] | None
    """``None`` 表示海报不动 (只有整部片一张横图都没有时才重排)."""
    no_cover: bool
    """竖图去掉之后没有任何横图 / 方图可当封套."""


def arrange_cover(
    thumbs: Sequence[str],
    posters: Sequence[str],
    sizes: Mapping[str, Size | None],
    *,
    thumb_barred: Collection[str] = (),
    poster_barred: Collection[str] = (),
    placeholders: Collection[str] = (),
) -> CoverArrangement:
    """首张封套候选是竖图或比 DVD 封套宽时的重排; 其余原样返回.

    首张更宽: 后面有不在 ``thumb_barred`` 里的 DVD 封套就提到最前.

    有横图: 提到最前, 先提不在 ``thumb_barred`` 里的, 没有才提里面的. 没有横图: 竖图退出封套候选,
    海报取封套与海报候选里最大的竖图 (``pick_portrait``), 其余海报候选里的小竖图去掉.
    ``placeholders`` (下到过、认出是占位图的 ``placeholder_urls``, 和判定不采用的 ``ResourceStore.not_adopted``) 这时也退出封套候选:
    它们不是封套, 留着会被当封套显示. 一时没下到的不在其中, 照旧留着等重试.
    这里收到的宣传横幅 (``is_promo_banner``) 先从封套候选里去掉 (调用方只在首张需要重排时才进来)."""
    if any(is_promo_banner(u, sizes.get(u)) for u in thumbs):
        real = [u for u in thumbs if not is_promo_banner(u, sizes.get(u))]
        if not real:
            return CoverArrangement([], None, None, True)
        return arrange_cover(
            real,
            posters,
            sizes,
            thumb_barred=thumb_barred,
            poster_barred=poster_barred,
            placeholders=placeholders,
        )
    jacket = find_jacket_over_wide(thumbs, sizes, thumb_barred)
    if HD_BEATS_DVD_TIER:
        jacket = _hd_wide_over_dvd(thumbs, sizes, thumb_barred)
    if jacket is not None:
        return CoverArrangement([jacket.url, *(u for u in thumbs if u != jacket.url)], jacket, None, False)
    lifted, lift = lift_landscape(thumbs, sizes, thumb_barred)
    if lift is None:
        lifted, lift = lift_landscape(thumbs, sizes)
    if lift is not None or not thumbs or orientation_of(sizes.get(thumbs[0])) is not Orientation.PORTRAIT:
        return CoverArrangement(lifted, lift, None, False)
    portraits = [u for u in thumbs if orientation_of(sizes.get(u)) is Orientation.PORTRAIT]
    rest = [u for u in thumbs if u not in portraits and u not in placeholders]
    best = pick_portrait([*posters, *portraits], sizes, poster_barred)
    kept = [u for u in posters if u != best and not is_small_portrait(sizes.get(u))]
    no_cover = not any(orientation_of(sizes.get(u)) is not None for u in rest)
    return CoverArrangement(rest, None, [best, *kept] if best else kept, no_cover)


async def sample_jacket(
    store: ResourceStore,
    samples: Sequence[str],
    fronts: Sequence[str],
    *,
    front_ratio: float,
    client: WebClient | None = None,
    size_policy: SizePolicy | None = None,
    notes: list[str] | None = None,
) -> tuple[str, Size] | None:
    """(fork) ``samples`` (DMM 剧照首张) 里第一张是本片封套扫描图的 (见模块说明) 与它的尺寸; 没有返回 ``None``.

    ``fronts`` 是本片的封面 / 海报网址, 只拿其中缓存里有的竖图比正面; 一张都没有时无从核对, 不认.
    不给 ``client`` 时只看缓存, 不发请求. 没认出来、但有图正面「差一点」(``duga_cover.NEAR_FRONT``) 时往 ``notes`` 记一笔."""
    sizes = await cached_sizes(store, fronts)
    paths = [
        path
        for url, size in sizes.items()
        if orientation_of(size) is Orientation.PORTRAIT and (path := await store.resolve(url)) is not None
    ]
    if not paths:
        return None
    judged: set[str] = set()  # (fork) DMM 两个图床的同一张剧照: 前一张读到了就不再下另一张
    for url in samples:
        picture = dmm_picture_key(url)
        if picture in judged:
            continue
        local = (
            await store.resolve(url)
            if client is None
            else await store.acquire(
                url, client, recheck_hours=None, kind=extrafanart_kind(url), size_policy=size_policy
            )
        )
        size = await asyncio.to_thread(probe_oriented_size, local) if local is not None else None
        if local is None or size is None:
            continue
        judged.add(picture)
        if not is_dvd_jacket(size):
            continue
        best = 0.0
        for path in paths:
            value = await asyncio.to_thread(front_correlation, path, local, front_ratio=front_ratio)
            if value is not None and value >= SAME_FRONT:
                return url, size
            best = max(best, value or 0.0)
        if notes is not None and best >= NEAR_FRONT:
            notes.append(f"cover_orient:sample_jacket:near:{best:.2f}:{short_hash(url)}")
    return None


def dmm_picture_key(url: str) -> str:
    """(fork) DMM 普通图床 (``pics``) 与高清图床 (``awsimgsrc/pics_dig``) 的同一张图给同一个键; 别的网址原样返回."""
    parts = urlsplit(url)
    if (parts.hostname or "") not in DMM_IMAGE_HOSTS:
        return url
    return parts.path.removeprefix("/pics_dig")


def lift_note(lift: Lift, *, source: str | None, url_hash: str) -> str:
    """第二层 steps 的留痕: ``cover_orient:lifted:<站>:<宽x高>:over:<宽x高>:<网址短哈希>``."""
    return (
        f"cover_orient:lifted:{source or '?'}:{lift.size[0]}x{lift.size[1]}"
        f":over:{lift.front_size[0]}x{lift.front_size[1]}:{url_hash}"
    )


async def cached_sizes(store: ResourceStore, urls: Sequence[str]) -> dict[str, Size | None]:
    """资源缓存里已有文件的尺寸 (EXIF 转正后, 超分之前); 没缓存 / 读不出的记 ``None``. 只读本地, 不联网."""
    out: dict[str, Size | None] = {}
    for url in dict.fromkeys(urls):
        path = await store.resolve(url)
        size = await asyncio.to_thread(probe_oriented_size, path) if path is not None else None
        if size is not None and (record := await store.get_by_url(url)) is not None:
            size = _before_upscale(record.meta, size)
        out[url] = size
    return out


async def settled_hd_covers(
    store: ResourceStore, current: str | None, candidates: Sequence[str], *, front_ratio: float, tolerance: float
) -> set[str]:
    """(fork) 只看缓存就能断定不会换掉现用封面 ``current`` 的候选: 尺寸已知而不比同档 DMM 普通图大的高清图; 与现用同一画面
    又不明显更大的高清图 (换上也会留用现用, ``pipeline._keep_current_cover``); 现用是配信版时,
    正面与现用相同 (或不成 DVD 封套) 的 DVD 商品图. 缓存里判不了的不在其中. ``lineage/image_drift`` 据此不把它们算作「没取舍过」."""
    sizes = await cached_sizes(store, [*candidates, *([current] if current else [])])
    normal = _normal_long_sides(candidates, sizes)
    all_normal_known = all(sizes.get(u) for u in candidates if is_dmm_normal(u))
    settled: set[str] = set()
    for url in candidates:
        size = sizes.get(url)
        if not is_hd_host(url) or size is None or (tier := tier_of(size)) is None:
            continue
        if (tier in normal and max(size) <= normal[tier]) or (tier not in normal and all_normal_known):
            settled.add(url)
    cached = {
        url for url in sizes if await store.resolve(url) is not None
    }  # 与挑重做对象同一口径: 缓存里有文件就算下过
    if current is not None and hd_cover_group([current, *candidates], cached) is None:
        settled |= {url for url in candidates if is_hd_host(url)}  # 挑重做对象时不挑的, 这里同样不算没取舍过
    if current is not None and current in candidates:
        settled |= await _other_picture(store, current, candidates, sizes, front_ratio=front_ratio, tolerance=tolerance)
    if current is not None:
        settled |= await _kept_over(store, current, candidates, sizes, front_ratio=front_ratio, tolerance=tolerance)
    if current is None or not is_dmm_digital(current):
        return settled
    dvd = [u for u in candidates if is_dmm_dvd(u)]
    if not dvd:
        return settled
    jackets = [u for u in dvd if tier_of(sizes.get(u)) is Tier.JACKET]
    keeps = all(sizes.get(u) for u in dvd)
    if keeps and jackets:  # 有一张正面相同才算: 都不同的要换回 DVD 封套
        front = await store.resolve(current)
        keeps = False
        for url in jackets:
            path = await store.resolve(url)
            if front and path and await asyncio.to_thread(same_front, front, path, front_ratio=front_ratio):
                keeps = True
                break
    # 能换回 DVD 封套的: 即使尺寸不比普通图大也要取舍
    return settled | set(dvd) if keeps else settled - set(dvd)


async def _other_picture(
    store: ResourceStore,
    current: str,
    candidates: Sequence[str],
    sizes: Mapping[str, Size | None],
    *,
    front_ratio: float,
    tolerance: float,
) -> set[str]:
    """(fork, Q326) 现用是它那一档排第一的标准封套, 而高清图正面是另一幅画 (另排版): ``hd_first`` 不会提前它, 重做也不会换."""
    size = sizes.get(current)
    if size is None or (tier := tier_of(size)) is None or not same_shape(size, STANDARD_JACKET, tolerance=tolerance):
        return set()
    if current != next((u for u in candidates if (s := sizes.get(u)) and tier_of(s) is tier), None):
        return set()
    later = [u for u in candidates if u != current and is_hd_host(u) and (s := sizes.get(u)) and tier_of(s) is tier]
    front = await store.resolve(current) if later else None
    if front is None:
        return set()
    out: set[str] = set()
    for url in later:
        path = await store.resolve(url)
        if path is not None and not await asyncio.to_thread(same_front, front, path, front_ratio=front_ratio):
            out.add(url)
    return out


async def _kept_over(
    store: ResourceStore,
    current: str,
    candidates: Sequence[str],
    sizes: Mapping[str, Size | None],
    *,
    front_ratio: float,
    tolerance: float,
) -> set[str]:
    """(fork) 挑出来也会留用现用 ``current`` 的高清候选: 宽高比相近、不明显更大、正面同一幅画. 带水印与宣传横幅的现用图不留."""
    size = sizes.get(current)
    if size is None or is_promo_banner(current, size) or is_watermarked_url(current):
        return set()
    near = [
        u
        for u in candidates
        if u != current
        and is_hd_host(u)
        and (other := sizes.get(u)) is not None
        and not clearly_larger(other, size)
        and same_shape(other, size, tolerance=tolerance)
    ]
    front = await store.resolve(current) if near else None
    if front is None:
        return set()
    out: set[str] = set()
    for url in near:
        path = await store.resolve(url)
        if path is not None and await asyncio.to_thread(same_front, front, path, front_ratio=front_ratio):
            out.add(url)
    return out


async def placeholder_urls(store: ResourceStore, urls: Sequence[str]) -> set[str]:
    """资源缓存里打了占位图标记的网址."""
    out: set[str] = set()
    for url in dict.fromkeys(urls):
        record = await store.get_by_url(url)
        if record is not None and isinstance((record.meta or {}).get(META_PLACEHOLDER), dict):
            out.add(url)
    return out


def _before_upscale(meta: object, size: Size) -> Size:
    """早先超分是就地覆盖的 (``meta.sr`` 只记倍率): 按倍率除回, 免得放大过的小图过了门槛."""
    sr = meta.get("sr") if isinstance(meta, dict) else None
    if not isinstance(sr, dict) or "file" in sr or not isinstance(scale := sr.get("scale"), int) or scale <= 0:
        return size
    return size[0] // scale, size[1] // scale


async def poster_crop_origin(store: ResourceStore, poster_urls: Sequence[str]) -> str | None:
    """当前海报是裁出来的就返回它的裁切来源图网址 (资源 meta 的 ``src``); 远程图 / 查不到 / 不是裁的返回 ``None``.

    自动裁的海报在 ``poster_urls`` 里存内部地址 ``/api/resources/<hash>`` (资源表里的 url 是 ``derived:…``), 先按 hash 解析再读 meta."""
    if not poster_urls:
        return None
    url = poster_urls[0]
    if (token := internal_url_hash(url)) is not None:
        found = await store.get_by_url_hash(token)
        record = found[0] if found is not None else None
    else:
        record = await store.get_by_url(url)
    meta = record.meta if record is not None else None
    if (
        isinstance(meta, dict)
        and meta.get("op") == "crop"
        and isinstance(src := meta.get("src"), str)
        and src.startswith(("http://", "https://", f"{RESOURCE_URL_PREFIX}/"))  # derived:… 之类前端加载不了的不算
    ):
        return src
    return None


async def crop_source(store: ResourceStore, poster_urls: Sequence[str], thumb_urls: Sequence[str]) -> str | None:
    """手动裁海报该从哪张图裁: 当前海报的裁切来源 (``poster_crop_origin``) → 第一张竖图 → ``thumb_urls[0]``.

    fanart 主选提前成横图之后, ``thumb_urls[0]`` 不再是自动海报的裁切来源 (那是竖的正面图); 竖图判断只读缓存, 不联网."""
    if (origin := await poster_crop_origin(store, poster_urls)) is not None:
        return origin
    sizes = await cached_sizes(store, thumb_urls)
    for url in thumb_urls:
        if orientation_of(sizes.get(url)) is Orientation.PORTRAIT:
            return url
    return thumb_urls[0] if thumb_urls else None
