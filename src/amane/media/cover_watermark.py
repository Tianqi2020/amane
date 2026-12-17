"""带水印的封面来源 (本 fork 新增, 见 docs/dev/lineage.md「封面水印」).

javdb 的封面 (``jdbstatic`` 图床) 中央压着「javdb.com」字样. 有干净的候选时它排在所有干净候选后面、不当主选; 本地已有的图如果就是
带水印的 javdb 图, 新主选是干净图时整理换掉它是想要的结果, 不必人工确认 (见 ``handlers/cover_review``).
水印不进比较: 9x8 灰度缩略哈希几乎看不见这行细字 (同一张图带水印与不带水印的距离是 0), 比对 (``cover_hash``) 不为它改.
"""

from __future__ import annotations

from collections.abc import Sequence
from pathlib import Path
from urllib.parse import urlsplit

from PIL import Image, ImageChops

from .placeholders import is_placeholder_url

WATERMARKED_HOSTS = ("jdbstatic.com", "javdb.com")
"""图片网址的主机 (含子域) 属于它们的封面带水印."""

COPY_SIZE = (400, 280)
"""判本地图是不是带水印那张的副本时, 两张图缩到的同一大小."""

COPY_MEAN_DIFF = 6.0
"""整张平均灰度差不超过它才算同一张图 (JPEG 重压与缩放的噪声一般在 3 以内)."""

BAND_BOX = (0.25, 0.38, 0.75, 0.62)
"""水印所在带 (相对宽高的 左 / 上 / 右 / 下), 与整张相比: 副本里这一带和对方也一样 (连水印一起), 干净图里这一带有水印的差."""

BAND_STRONG_DIFF = 20
"""水印带里灰度差超过它的像素算「有差」."""

BAND_STRONG_SHARE = 0.015
"""带里有差的像素占比不超过它才算连水印一起复制 (同一张图的副本在 0.2% 以内; 干净版与带水印版在带里差一行字, 占 8% 以上)."""


def is_watermarked_url(url: str) -> bool:
    """占位图 (「没有图」) 不是封面, 不算带水印的封面."""
    if is_placeholder_url(url):
        return False
    host = (urlsplit(url).hostname or "").lower()
    return any(host == h or host.endswith(f".{h}") for h in WATERMARKED_HOSTS)


def clean_first(urls: Sequence[str]) -> list[str]:
    """带水印的网址排到所有干净候选之后 (各自保序); 候选全是带水印的 (或全是干净的) 时原样返回. 调用在下载挑选之前:
    先下干净的, 它们都下不到时才轮到带水印的 (``_winner_first`` 保留余下候选作后备)."""
    clean = [u for u in urls if not is_watermarked_url(u)]
    return [*clean, *(u for u in urls if is_watermarked_url(u))] if clean else list(urls)


def _gray(path: Path) -> Image.Image | None:
    try:
        with Image.open(path) as opened:
            opened.load()
            return opened.convert("L").resize(COPY_SIZE, Image.Resampling.BILINEAR)
    except Exception:
        return None


def _mean(image: Image.Image) -> float:
    histogram = image.histogram()
    total = sum(histogram)
    return sum(i * n for i, n in enumerate(histogram)) / total if total else 0.0


def is_watermarked_copy(local: Path, watermarked: Path) -> bool:
    """``local`` 是 ``watermarked`` 那张带水印图的副本 (连水印一起): 整张和水印带里都与它几乎一样.
    本地图是干净版 (只有水印带里不一样) 或另一张图时返回 False."""
    a, b = _gray(local), _gray(watermarked)
    if a is None or b is None:
        return False
    diff = ImageChops.difference(a, b)
    if _mean(diff) > COPY_MEAN_DIFF:
        return False
    width, height = COPY_SIZE
    left, top, right, bottom = BAND_BOX
    band = diff.crop((round(width * left), round(height * top), round(width * right), round(height * bottom)))
    histogram = band.histogram()
    total = sum(histogram)
    strong = sum(histogram[BAND_STRONG_DIFF + 1 :])
    return total > 0 and strong / total <= BAND_STRONG_SHARE


PRESENT_BAND_SHARE = 0.07
"""有水印: 与干净的同一张图相比, 水印带里有差的像素占比至少这么多 (已缓存的 javdb 封面里有水印的在 9.5% ~ 11%, 没有的是 0)."""

PRESENT_RATIO_TOLERANCE = 0.04
"""对照图的宽高比与带水印图相差不超过它 (相对) 才可比: 宽高比不同就不是同一块构图, 差异里分不出水印."""

SAME_PICTURE_SHARE = 0.2
"""整张里有差的像素不超过它才算同一张图 (否则是别的图, 不能拿来对照)."""


def _share(diff: Image.Image, box: tuple[float, float, float, float] | None = None) -> float:
    if box is not None:
        width, height = diff.size
        left, top, right, bottom = box
        diff = diff.crop((round(width * left), round(height * top), round(width * right), round(height * bottom)))
    histogram = diff.histogram()
    total = sum(histogram)
    return sum(histogram[BAND_STRONG_DIFF + 1 :]) / total if total else 0.0


def has_watermark(candidate: Path, reference: Path) -> bool:
    """``candidate`` 上有水印: 拿一张同一块构图的干净图 ``reference`` 对照, 水印带里有差而整张其余处几乎没有.
    宽高比对不上、不是同一张图、读不出时返回 False (无从确认, 当作没有). 不是每张 javdb 封面都有水印 (已缓存的约三分之一有)."""
    try:
        with Image.open(candidate) as c, Image.open(reference) as r:
            ratio_c, ratio_r = c.width / c.height, r.width / r.height
    except Exception:
        return False
    if abs(ratio_c - ratio_r) / ratio_r > PRESENT_RATIO_TOLERANCE:
        return False
    a, b = _gray(candidate), _gray(reference)
    if a is None or b is None:
        return False
    diff = ImageChops.difference(a, b)
    whole = _share(diff)
    return (
        whole <= SAME_PICTURE_SHARE
        and _share(diff, BAND_BOX) >= PRESENT_BAND_SHARE
        and whole * 2 <= _share(diff, BAND_BOX)
    )
