"""(fork) DUGA 的大封面: 现用的封面有同一张更大的 DUGA 图时换成它 (用户 2026-12-24 定), 来源单独标成 ``duga``, 不混进 DMM.

DUGA 的封面多为 1000 x 672, 不少片的 DMM 封面只有 800 x 538. 地址就在 avbase 的快照里 (一个作品列出各店商品),
没有快照的由合集识别的补查顺路取到 (``compilation/covers.py``), 不用登录 DUGA.
avbase 是聚合站, 挂的 DUGA 商品编号多半对不出番号, 所以不凭编号认: 先照常挑出封面, 再下 DUGA 图逐块比对, 是同一张而且更大才换.
DUGA 会改封面: 用圆点盖掉片名里的字、把字换掉或打码 (T38-003、REAL-923、RCTD-644、NHDTB-397), 整张的感知哈希看不出来,
对齐后逐小块比对才看得出, 这种不用.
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
"""留痕前缀: 与原封面比对过, 换上了."""

RETRY_NOTE = "duga_cover:retry"
"""留痕前缀: 一时没下到 (不是上游答复的「没有」), 这次不算比过."""

MIN_GAIN = 1.1
"""宽和高都至少是现用封面的这么多倍才值得换."""

MAX_BLOCK_DIFF = 18.0
"""对齐后逐小块比对, 差得最多的那一块不超过它才算同一张图. 实测 (2026-12-25, DUGA 更大的 201 部): 盖字、换字的最低 21 (KRI-090 把片名打了码,
DOCP-379 换了片长), 用圆点盖一个字的 32 以上; 没改过的几乎都在 18 以下, 超过的十来部 (条形码、马赛克不同) 留用原来的封面."""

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


def cover_identity(thumb_urls: Sequence[str]) -> str:
    """认主选封面是哪部片时看的网址: 换成 DUGA 图时 (网址认不出番号) 看被它换下、排在它后面的原封面, 两张已比对过是同一张."""
    first = thumb_urls[0]
    return next((url for url in thumb_urls[1:] if not is_duga(url)), first) if is_duga(first) else first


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


def _worst(one: Image.Image, two: Image.Image) -> float:
    a, b = one.getchannel("Y"), two.getchannel("Y")
    width, height = _SIZE
    half = (width // 2, height // 2)
    block, step, reach = _COARSE
    left = _levelled(a.resize(half, Image.Resampling.BILINEAR), 0.8)
    found = _match(left, _levelled(b.resize(half, Image.Resampling.BILINEAR), 0.8), block, step, reach)
    texture = np.array([[left[y : y + block, x : x + block].std() for x in found.cols] for y in found.rows])
    usable = (texture > _MIN_TEXTURE).ravel()
    if usable.sum() < _MIN_TEXTURED:
        return float("inf")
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
        return float("inf")  # 对不齐: 不是同一张图
    box = (x0, y0, x1, y1)
    old, new = one.crop(box), aligned.crop(box)
    pairs = [
        (_levelled(old.getchannel("Y"), 1.2), _levelled(new.getchannel("Y"), 1.2)),
        *((_colour(old, channel), _colour(new, channel)) for channel in ("Cb", "Cr")),
    ]
    return max(float(_match(left, right, *_FINE).diff.max()) for left, right in pairs)


def worst_block_diff(a: Path, b: Path) -> float | None:
    """两张图对齐后分小块比 (明暗与两个色度), 返回最不像的那一块的平均差; 读不出为 ``None``. ``b`` 是较大的那张."""
    try:
        with Image.open(a) as one, Image.open(b) as two:
            small = one.convert("YCbCr").resize(_SIZE, Image.Resampling.LANCZOS)
            large = two.convert("YCbCr")
    except Exception as error:
        logger.warning("cover not readable for comparison", current=str(a), candidate=str(b), error=str(error))
        return None
    return _worst(small, large)


@dataclass(frozen=True)
class DugaPick:
    """换上的 DUGA 封面."""

    url: str
    local: Path
    size: tuple[int, int]


async def larger_duga_cover(
    urls: Iterable[str],
    current: tuple[str, Path, tuple[int, int]],
    store: ResourceStore,
    client: WebClient,
    *,
    recheck_hours: float | None = None,
    size_policy: SizePolicy | None = None,
) -> tuple[DugaPick | None, list[str]]:
    """``current`` (地址, 本地文件, 原始尺寸) 是照常挑出的封面; 返回同一张更大的 DUGA 图 (没有为 ``None``) 与留痕."""
    current_url, current_local, (width, height) = current
    notes: list[str] = []
    if is_duga(current_url):
        return None, notes
    for url in urls:
        verdicts: list[str] = []
        local = await store.acquire(
            url, client, recheck_hours=recheck_hours, kind="cover", size_policy=size_policy, verdict_out=verdicts
        )
        size = await asyncio.to_thread(probe_oriented_size, local) if local is not None else None
        if local is None or size is None:
            state = RETRY_NOTE if VERDICT_TRANSIENT in verdicts else "duga_cover:rejected:unavailable"
            notes.append(f"{state}:{short_hash(url)}")
            continue
        text = f"{size[0]}x{size[1]}:vs:{width}x{height}:{short_hash(url)}"
        if size[0] < width * MIN_GAIN or size[1] < height * MIN_GAIN:
            notes.append(f"duga_cover:rejected:not_larger:{text}")
            continue
        if abs(size[0] * height / (size[1] * width) - 1) > _MAX_RATIO_DIFF:
            notes.append(f"duga_cover:rejected:different_shape:{text}")
            continue
        diff = await asyncio.to_thread(worst_block_diff, current_local, local)
        if diff is None or diff > MAX_BLOCK_DIFF:
            notes.append(f"duga_cover:rejected:different_picture:{text}")
            logger.info("duga cover differs from the current one", url=url, current=current_url, diff=diff)
            continue
        notes.append(f"{USED_NOTE}:{text}")
        logger.info("larger duga cover used", url=url, over=current_url, size=size, over_size=(width, height))
        return DugaPick(url, local, size), notes
    return None, notes
