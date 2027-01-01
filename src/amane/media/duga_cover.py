"""(fork) DUGA 的大封面: 现用的封面有同一张更大的 DUGA 图时换成它 (用户 2026-12-24 定), 来源单独标成 ``duga``, 不混进 DMM.
同一套比对与换图规则也用于版次与文件不同的片商官网封面 (``AggregatedMetadata.edition_covers``), 留痕前缀 ``edition_cover``.

DUGA 的封面多为 1000 x 672, 不少片的 DMM 封面只有 800 x 538. 地址就在 avbase 的快照里 (一个作品列出各店商品),
没有快照的由合集识别的补查顺路取到 (``compilation/covers.py``), 不用登录 DUGA.
avbase 是聚合站, 挂的 DUGA 商品编号多半对不出番号, 所以不凭编号认: 先照常挑出封面, 再下 DUGA 图逐块比对, 是同一张而且更大才换.
DUGA 会改封面: 用圆点盖掉片名里的字、把字换掉或打码 (T38-003、REAL-923、RCTD-644、NHDTB-397), 整张的感知哈希看不出来,
对齐后逐小块比对才看得出, 这种不用. 小字宣传语换掉或抹掉时平均差很小, 另看局部相关; 条形码两家印得不一样, 不比.
"""

from __future__ import annotations

import asyncio
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any
from urllib.parse import urlsplit

import numpy as np
import structlog
from PIL import Image, ImageFilter

from .cover_ratio import short_hash
from .images import probe_oriented_size
from .stills_round import VERDICT_TRANSIENT

if TYPE_CHECKING:
    from ..net.http import WebClient
    from .placeholders import SizePolicy
    from .resource_store import ResourceStore

logger = structlog.get_logger()

DUGA_SOURCE = "duga"
"""DUGA 封面在 ``item_sources`` 里的来源标签 (地址虽取自 avbase 的快照, 图是 DUGA 的)."""

USED_NOTE = "duga_cover:used"
DIFFERENT_PICTURE_NOTE = "duga_cover:rejected:different_picture"
"""留痕前缀: 与原封面比对过, 换上了."""

UNREADABLE_NOTE = "duga_cover:rejected:unreadable"
"""(fork) 留痕前缀: 图读不出, 没比成."""

RETRY_NOTE = "duga_cover:retry"
"""留痕前缀: 一时没下到 (不是上游答复的「没有」), 这次不算比过."""

EDITION_NOTE = "edition_cover"
"""版次官网封面的留痕前缀 (DUGA 的是 ``duga_cover``)."""

RULE_SENSITIVE_RESULTS = (
    ":used:",
    ":rejected:different_picture:",
    ":rejected:different_shape:",
    ":rejected:unreadable:",  # (fork) 读不出没比成: 规则升版时照旧重比
)
"""比对结论里可能随比对规则改变的几种 (留痕里的片段); 「不够大」「取不到」与规则无关."""

COMPARE_NOTES = ("duga_cover:", f"{EDITION_NOTE}:")
"""比对过候选封面的留痕前缀."""

RETRY_NOTES = (RETRY_NOTE, f"{EDITION_NOTE}:retry")

MIN_GAIN = 1.1
"""宽和高都至少是现用封面的这么多倍才值得换."""

_SHRINK_OVER, _SHRINK_TO = 1200, 1000
"""较大那张宽过 ``_SHRINK_OVER`` 时先缩到 ``_SHRINK_TO`` 宽: 对齐用的仿射变换不抗锯齿, 大图直接缩下来混叠会被当成改过字."""

COMPARE_VERSION = 2
"""比对规则的版本, 算进比对记录的摘要 (``lineage/image_drift.covers_digest``). 改了判断就加一; 存量里结论可能随规则改变的
(``RULE_SENSITIVE_RESULTS``) 会重比, 其余照认旧记录."""

MAX_BLOCK_DIFF = 18.0
"""对齐后逐小块比对 (条形码处不算), 差得最多的那一块不超过它, 而且没有改过字的地方 (``_rewritten``) 才算同一张图.
实测 (2026-12-25, DUGA 更大的 984 对): 只看块差时, 条形码混叠使 98 部没改过的超过 18 (最高约 40), 换掉或抹掉一句小字的
(ABW-140、ABW-295) 反而在 18 以下."""

_HOSTS = ("duga.jp",)
_SIZE = (800, 536)
_COARSE = (32, 16, 6)
"""缩到一半找对齐: 块边长、步长、上下左右各找多少像素 (两家扫描的裁边略有出入)."""
_FINE = (12, 4, 2)
"""对齐后在 ``_SIZE`` 上比: 块要小到一个圆点盖住一个字时整块都不同."""
_EDGE = 6
"""四周这么多像素不比: 裁边不同, 对齐后可能是空的."""
_MIN_TEXTURE = 8.0
"""块内明暗变化小于它的 (纯色) 位置说明不了偏移."""
_MIN_TEXTURED = 40
"""有明暗变化的块少于这么多 (几乎是空白图) 时无从比较, 不算同一张. 实测的封面最少 322 块."""
_MAX_RATIO_DIFF = 0.03
"""宽高比的相对差超过它是拉伸或裁过的, 不用."""
_FRONT_SIZE = (24, 34)
_SAME_FRONT = 0.9
NEAR_FRONT = 0.8
"""(fork, Q625) 正面相关系数落在它与 ``_SAME_FRONT`` 之间的是「差一点」, 借封套时留痕, 门槛不动."""
"""``same_front`` 的缩图尺寸与相关系数门槛. 实测 (2026-12-29 开发版已下载的图): 同一正面的都不低于 0.9
(多数 0.98 以上), 只有封底或另一幅正面的不超过 0.8, 无关的两张不超过 0.5."""
_BAR_WINDOW = (16, 36)
"""认条形码的窗 (沿条纹 x 跨条纹)."""
_BAR_CONTRAST = 12.0
_BAR_RATIO = 5.0
"""窗内跨条纹的明暗起伏超过 ``_BAR_CONTRAST``, 且是沿条纹起伏的 ``_BAR_RATIO`` 倍以上, 算条形码."""
_BAR_GRID = 4
_BAR_MARGIN = 14
"""逐块比时条形码处向外扩这么多: 模糊与缩放的混叠会漫出条纹本身."""
_WINDOW = 16
_WINDOW_STEP = 4
"""局部相关的小窗边长与步长, 前者是后者的整数倍."""
_WINDOW_REACH = 2
_WINDOW_TEXTURE = 9.0
"""现用图窗内的标准差小于它的不看: 纯色处的相关系数只反映噪声."""
_LOW_CORRELATION = 0.75
_MIN_CORRELATION = 0.7
_MIN_WINDOWS = 8
"""相关低于 ``_LOW_CORRELATION`` 的相邻小窗连成一片, 够 ``_MIN_WINDOWS`` 个且最低处低于 ``_MIN_CORRELATION`` 算改过字."""


def cover_identity(thumb_urls: Sequence[str]) -> str:
    """认主选封面是哪部片时看的网址: 换成 DUGA 图时 (网址认不出番号) 看被它换下、排在它后面的原封面, 两张已比对过是同一张."""
    first = thumb_urls[0]
    return next((url for url in thumb_urls[1:] if not is_duga(url)), first) if is_duga(first) else first


def identity_cover(thumb_urls: Sequence[str], *, compared: bool) -> str:
    """(fork, Q550) 刮削核对与离线重判共用: DUGA 主选比对过 (``compared``) 才按原封面认身份, 没比对过的只看它自己 (认不出番号)."""
    return cover_identity(thumb_urls) if compared else thumb_urls[0]


def is_duga(url: str) -> bool:
    host = (urlsplit(url).hostname or "").lower()
    return any(host == h or host.endswith(f".{h}") for h in _HOSTS)


def duga_covers(raw: Mapping[str, Any] | None) -> list[str]:
    """各站快照里的 DUGA 封面地址. 身份核对排除 / 存疑的站不取; 标了旧数据的照取 (图要比对过才用)."""
    urls: list[str] = []
    for snap in (raw or {}).values():
        if not isinstance(snap, Mapping):
            continue
        mark = snap.get("_identity")
        if isinstance(mark, Mapping) and mark.get("state") in ("excluded", "held"):
            continue
        urls.extend(u for u in snap.get("thumb_urls") or [] if isinstance(u, str) and is_duga(u))
    return list(dict.fromkeys(urls))


def _levelled(image: Image.Image, blur: float) -> np.ndarray:
    """明暗与对比度拉平: 两家的图常有深浅差别."""
    gray = np.asarray(image.filter(ImageFilter.GaussianBlur(blur)), dtype=np.float64)
    return (gray - gray.mean()) / (gray.std() + 1e-6) * 50.0


@dataclass(frozen=True)
class _Match:
    """``left`` 每一块在 ``right`` 附近最像的位置: 平均差, 横向与纵向偏移 (像素)."""

    rows: np.ndarray
    cols: np.ndarray
    diff: np.ndarray
    dx: np.ndarray
    dy: np.ndarray


def _match(left: np.ndarray, right: np.ndarray, block: int, step: int, reach: int) -> _Match:
    height, width = left.shape
    rows, cols = np.arange(0, height - block + 1, step), np.arange(0, width - block + 1, step)
    best = np.full((len(rows), len(cols)), np.inf)
    moved_x, moved_y = np.zeros_like(best), np.zeros_like(best)
    padded = np.pad(right, reach, constant_values=1e5)  # 移出图外的位置不算
    bottom, side = rows + block, cols + block
    for dy in range(-reach, reach + 1):
        for dx in range(-reach, reach + 1):
            y, x = dy + reach, dx + reach
            total = np.pad(np.abs(left - padded[y : y + height, x : x + width]), ((1, 0), (1, 0))).cumsum(0).cumsum(1)
            mean = (
                total[np.ix_(bottom, side)]
                - total[np.ix_(rows, side)]
                - total[np.ix_(bottom, cols)]
                + total[np.ix_(rows, cols)]
            ) / (block * block)
            better = mean < best
            best[better], moved_x[better], moved_y[better] = mean[better], dx, dy
    return _Match(rows, cols, best, moved_x, moved_y)


def _line(position: np.ndarray, moved: np.ndarray, usable: np.ndarray) -> tuple[float, float]:
    """偏移随位置的变化 (缩放与平移): 去掉离群的块反复拟合."""
    if usable.sum() < 2:
        return 0.0, 0.0
    keep, slope, offset = usable, 0.0, 0.0
    for _ in range(4):
        slope, offset = (float(v) for v in np.polyfit(position[keep], moved[keep], 1))
        near = usable & (np.abs(slope * position + offset - moved) < 1.0)
        keep = near if near.sum() >= 20 else usable
    return slope, offset


def _inside(size: int, slope: float, offset: float) -> tuple[int, int]:
    """对齐后仍在图内的范围 (去掉 ``_EDGE``)."""
    at = np.arange(size) * (1 + slope) + offset
    valid = np.flatnonzero((at >= _EDGE) & (at < size - _EDGE))
    if not len(valid):
        return 0, 0
    return max(int(valid[0]), _EDGE), min(int(valid[-1]) + 1, size - _EDGE)


def _colour(image: Image.Image, channel: str) -> np.ndarray:
    """一个色度通道, 去掉整体偏色: 与底色亮度相同的字只有颜色看得出."""
    blurred = image.getchannel(channel).filter(ImageFilter.GaussianBlur(2))
    values = np.asarray(blurred, dtype=np.float64)
    return values - np.median(values)


def _integral(values: np.ndarray) -> np.ndarray:
    return np.pad(values, ((1, 0), (1, 0))).cumsum(0).cumsum(1)


def _spread(points: np.ndarray, before: tuple[int, int], after: tuple[int, int]) -> np.ndarray:
    """把每个点 ``p`` 铺成矩形 ``[p - before, p + after)``, 返回盖到的像素."""
    total = _integral(points.astype(np.int32))
    (y0, y1), (x0, x1) = (
        (np.clip(np.arange(size) - end + 1, 0, size), np.clip(np.arange(size) + begin + 1, 0, size))
        for size, begin, end in zip(points.shape, before, after, strict=True)
    )
    return total[np.ix_(y1, x1)] - total[np.ix_(y0, x1)] - total[np.ix_(y1, x0)] + total[np.ix_(y0, x0)] > 0


def _upright_bars(gray: np.ndarray) -> np.ndarray:
    """竖条纹 (条形码) 盖住的像素."""
    height, width = _BAR_WINDOW
    along = np.abs(np.diff(gray, axis=0, prepend=gray[:1]))
    across = np.abs(np.diff(gray, axis=1, prepend=gray[:, :1]))
    mean_along, mean_across = (
        (t[height:, width:] - t[:-height, width:] - t[height:, :-width] + t[:-height, :-width]) / (height * width)
        for t in (_integral(along), _integral(across))
    )
    found = (mean_across > _BAR_CONTRAST) & (mean_across > _BAR_RATIO * mean_along)
    points = np.zeros(gray.shape, dtype=bool)
    points[: found.shape[0] : _BAR_GRID, : found.shape[1] : _BAR_GRID] = found[::_BAR_GRID, ::_BAR_GRID]
    return _spread(points, (0, 0), _BAR_WINDOW)


def _barcode(gray: np.ndarray) -> np.ndarray:
    """横放和竖放的条形码."""
    return _upright_bars(gray) | _upright_bars(gray.T).T


def _widened(bars: np.ndarray) -> np.ndarray:
    points = np.zeros_like(bars)
    points[::_BAR_GRID, ::_BAR_GRID] = bars[::_BAR_GRID, ::_BAR_GRID]
    return _spread(points, (_BAR_MARGIN, _BAR_MARGIN), (_BAR_MARGIN, _BAR_MARGIN))


def _worst_outside(match: _Match, skipped: np.ndarray, block: int) -> float:
    """差得最多的块; 一半以上落在 ``skipped`` 里的块不算."""
    total = _integral(skipped.astype(np.int32))
    rows, cols, bottom, side = match.rows, match.cols, match.rows + block, match.cols + block
    count = (
        total[np.ix_(bottom, side)]
        - total[np.ix_(rows, side)]
        - total[np.ix_(bottom, cols)]
        + total[np.ix_(rows, cols)]
    )
    return float(np.where(count * 2 > block * block, 0.0, match.diff).max())


def _window_means(values: np.ndarray) -> np.ndarray:
    """每隔 ``_WINDOW_STEP`` 取一个小窗的均值 (先按步长分格求和, 再拼成窗)."""
    step, cells = _WINDOW_STEP, _WINDOW // _WINDOW_STEP
    rows, cols = values.shape[0] // step, values.shape[1] // step
    total = _integral(values[: rows * step, : cols * step].reshape(rows, step, cols, step).sum(axis=(1, 3)))
    return (
        total[cells:, cells:] - total[:-cells, cells:] - total[cells:, :-cells] + total[:-cells, :-cells]
    ) / _WINDOW**2


def _correlation(left: np.ndarray, right: np.ndarray) -> tuple[np.ndarray, np.ndarray]:
    """``left`` 每个小窗在 ``right`` 附近最高的相关系数, 以及 ``left`` 该窗的标准差."""
    mean = _window_means(left)
    variance = _window_means(left * left) - mean**2
    best = np.full(mean.shape, -1.0)
    for dy in range(-_WINDOW_REACH, _WINDOW_REACH + 1):
        for dx in range(-_WINDOW_REACH, _WINDOW_REACH + 1):
            moved = np.roll(right, (dy, dx), (0, 1))
            other = _window_means(moved)
            spread = np.maximum(variance, 1) * np.maximum(_window_means(moved * moved) - other**2, 1)
            np.maximum(best, (_window_means(left * moved) - mean * other) / np.sqrt(spread), out=best)
    return best, np.sqrt(np.maximum(variance, 0))


def _rewritten(left: np.ndarray, right: np.ndarray, bars: np.ndarray) -> int:
    """字被换掉或抹掉的小窗数: 块的平均差看不出细小的字, 相关系数看得出笔画对不上."""
    correlation, texture = _correlation(left, right)
    on_bars = _window_means(bars.astype(np.float64)) > 0
    low = (correlation < _LOW_CORRELATION) & (texture >= _WINDOW_TEXTURE) & ~on_bars
    left_over = {(int(y), int(x)) for y, x in zip(*np.nonzero(low), strict=True)}
    found = 0
    while left_over:
        group = [left_over.pop()]
        for y, x in group:  # 边走边往表尾加相邻的窗
            for near in ((y + 1, x), (y - 1, x), (y, x + 1), (y, x - 1)):
                if near in left_over:
                    left_over.remove(near)
                    group.append(near)
        if len(group) >= _MIN_WINDOWS and min(correlation[at] for at in group) < _MIN_CORRELATION:
            found += len(group)
    return found


@dataclass(frozen=True)
class CoverComparison:
    """两张封面比对的结果: 最不像的那一块的平均差 (对不齐为无穷大), 字改过的小窗数."""

    diff: float
    rewritten: int = 0

    @property
    def same(self) -> bool:
        return self.diff <= MAX_BLOCK_DIFF and not self.rewritten


def _compare(one: Image.Image, two: Image.Image) -> CoverComparison:
    a, b = one.getchannel("Y"), two.getchannel("Y")
    width, height = _SIZE
    half = (width // 2, height // 2)
    block, step, reach = _COARSE
    left = _levelled(a.resize(half, Image.Resampling.BILINEAR), 0.8)
    found = _match(left, _levelled(b.resize(half, Image.Resampling.BILINEAR), 0.8), block, step, reach)
    texture = np.array([[left[y : y + block, x : x + block].std() for x in found.cols] for y in found.rows])
    usable = (texture > _MIN_TEXTURE).ravel()
    if usable.sum() < _MIN_TEXTURED:
        return CoverComparison(float("inf"))
    xs, ys = np.meshgrid(found.cols + block // 2, found.rows + block // 2)
    kx, ox = _line(xs.ravel() * 2.0, found.dx.ravel() * 2, usable)
    ky, oy = _line(ys.ravel() * 2.0, found.dy.ravel() * 2, usable)
    fx, fy = b.width / width, b.height / height
    aligned = two.transform(
        _SIZE,
        Image.Transform.AFFINE,
        ((1 + kx) * fx, 0, ox * fx, 0, (1 + ky) * fy, oy * fy),
        Image.Resampling.BICUBIC,
    )
    (x0, x1), (y0, y1) = _inside(width, kx, ox), _inside(height, ky, oy)
    if x1 - x0 < width // 2 or y1 - y0 < height // 2:
        return CoverComparison(float("inf"))  # 对不齐: 不是同一张图
    box = (x0, y0, x1, y1)
    old, new = one.crop(box), aligned.crop(box)
    gray = (_levelled(old.getchannel("Y"), 1.2), _levelled(new.getchannel("Y"), 1.2))
    bars = _barcode(gray[0]) | _barcode(gray[1])
    skipped = _widened(bars)
    pairs = [gray, *((_colour(old, channel), _colour(new, channel)) for channel in ("Cb", "Cr"))]
    diff = max(_worst_outside(_match(first, second, *_FINE), skipped, _FINE[0]) for first, second in pairs)
    return CoverComparison(diff, _rewritten(*gray, bars))


def compare_covers(a: Path, b: Path) -> CoverComparison | None:
    """两张图对齐后分小块比 (明暗与两个色度) 并找改过的字; 读不出为 ``None``. ``b`` 是较大的那张."""
    try:
        with Image.open(a) as one, Image.open(b) as two:
            small = one.convert("YCbCr").resize(_SIZE, Image.Resampling.LANCZOS)
            large = two.convert("YCbCr")
        if large.width > _SHRINK_OVER:
            height = round(large.height * _SHRINK_TO / large.width)
            large = large.resize((_SHRINK_TO, height), Image.Resampling.LANCZOS)
    except Exception as error:
        logger.warning("cover not readable for comparison", current=str(a), candidate=str(b), error=str(error))
        return None
    return _compare(small, large)


@dataclass(frozen=True)
class CoverPick:
    """换上的更大封面."""

    url: str
    local: Path
    size: tuple[int, int]


def same_shape(size: tuple[int, int], reference: tuple[int, int], *, tolerance: float = _MAX_RATIO_DIFF) -> bool:
    """宽高比相近 (不是拉伸或裁过的)."""
    return abs(size[0] * reference[1] / (size[1] * reference[0]) - 1) <= tolerance


def same_front(a: Path, b: Path, *, front_ratio: float) -> bool:
    """两张封套的正面 (右侧, 宽为高的 ``front_ratio`` 倍, 即海报裁切比例 ``poster_ratio``) 是不是同一幅画: 只看大的构图, 条形码、价格、角标的差别不算;
    读不出为假. 要求逐字一致的是 ``compare_covers``."""
    value = front_correlation(a, b, front_ratio=front_ratio)
    return value is not None and value >= _SAME_FRONT


def front_correlation(a: Path, b: Path, *, front_ratio: float) -> float | None:
    """(fork) ``same_front`` 比的相关系数; 读不出为 ``None``."""
    try:
        one, two = _front(a, front_ratio), _front(b, front_ratio)
    except Exception as error:
        logger.warning("cover not readable for comparison", current=str(a), candidate=str(b), error=str(error))
        return None
    return float((one * two).mean())


def _front(path: Path, front_ratio: float) -> np.ndarray:
    with Image.open(path) as image:
        gray = image.convert("L")
    width = min(gray.width, round(gray.height * front_ratio))
    box = (gray.width - width, 0, gray.width, gray.height)
    values = np.asarray(gray.crop(box).resize(_FRONT_SIZE, Image.Resampling.BOX), dtype=np.float64)
    return (values - values.mean()) / (values.std() + 1e-6)


def clearly_larger(size: tuple[int, int], reference: tuple[int, int]) -> bool:
    return size[0] >= reference[0] * MIN_GAIN and size[1] >= reference[1] * MIN_GAIN


async def larger_cover(
    urls: Iterable[str],
    current: tuple[str, Path, tuple[int, int]],
    store: ResourceStore,
    client: WebClient,
    *,
    recheck_hours: float | None = None,
    size_policy: SizePolicy | None = None,
    note: str = "duga_cover",
) -> tuple[CoverPick | None, list[str]]:
    """``current`` (地址, 本地文件, 原始尺寸) 是现在的封面; 返回 ``urls`` 里第一张同一画面且更大的 (没有为 ``None``) 与留痕 (前缀 ``note``).

    DUGA 那一轮 (``note`` 缺省) 现用的已是 DUGA 图时不比."""
    current_url, current_local, (width, height) = current
    notes: list[str] = []
    if note == "duga_cover" and is_duga(current_url):
        return None, notes
    for url in urls:
        if url == current_url:
            continue
        verdicts: list[str] = []
        local = await store.acquire(
            url, client, recheck_hours=recheck_hours, kind="cover", size_policy=size_policy, verdict_out=verdicts
        )
        size = await asyncio.to_thread(probe_oriented_size, local) if local is not None else None
        if local is None or size is None:
            state = f"{note}:retry" if VERDICT_TRANSIENT in verdicts else f"{note}:rejected:unavailable"
            notes.append(f"{state}:{short_hash(url)}")
            continue
        text = f"{size[0]}x{size[1]}:vs:{width}x{height}:{short_hash(url)}"
        if not clearly_larger(size, (width, height)):
            notes.append(f"{note}:rejected:not_larger:{text}")
            continue
        if not same_shape(size, (width, height)):
            notes.append(f"{note}:rejected:different_shape:{text}")
            continue
        result = await asyncio.to_thread(compare_covers, current_local, local)
        if result is None:  # 读不出 (原因已记日志): 没比成, 不能记成不是同一张
            notes.append(f"{note}:rejected:unreadable:{text}")
            continue
        if not result.same:
            notes.append(f"{note}:rejected:different_picture:{text}")
            logger.info(
                "larger cover differs from the current one",
                url=url,
                current=current_url,
                diff=result.diff,
                rewritten_windows=result.rewritten,
            )
            continue
        notes.append(f"{note}:used:{text}")
        logger.info("larger cover used", url=url, over=current_url, size=size, over_size=(width, height), kind=note)
        return CoverPick(url, local, size), notes
    return None, notes
