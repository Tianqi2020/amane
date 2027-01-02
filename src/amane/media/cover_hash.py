"""封面核对 (落盘前确认): 感知哈希比较各站封面、判低清、与本地已有图片比对. 只读, 同步函数, 调用方放进线程.

哈希用 dHash (9x8 灰度, 相邻像素左亮于右记 1, 共 64 位), 只依赖 Pillow; 差异用汉明距离.
横图 (封套扫描图, 正面在右半) 同时取右半张的哈希, 比较时取各视图配对里最小的距离, 免得整张封套对只有正面的图被判成差别很大.
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

from PIL import Image

from ..live_setting import live

HASH_WIDTH = 9
HASH_HEIGHT = 8
HASH_BITS = (HASH_WIDTH - 1) * HASH_HEIGHT

MISMATCH_DISTANCE = 16
"""汉明距离达到它算「差别很大」. 按开发库已缓存的封面标定 (2026-12-13, 901 部有两站以上封面的片): 同片不同站的距离
中位 0、95% 分位 1、99% 分位 2, 只有 2/903 达到 16 (RBK-012 的 38、MIDE-443 的 28); 不同片的距离中位 27、1% 分位 19,
低于 16 的只有 2/2269 (低于 24 的有 371, 所以原定的 24 会漏掉六分之一的错片). 封面都是同一种构图, 无关图的距离不到随机的 32."""

LOW_RESOLUTION_SHORT_SIDE = 300
"""封面短边小于它 (像素) 记低清待审. 同一批缓存封面短边的 1% 分位 535、中位 538, 低于 300 的只有 1/1804, 低于 500 的 5/1804."""

WIDE_RATIO = 1.3
"""宽高比不小于它的图当封套扫描图, 另取右半张 (正面) 参与比较."""


def mismatch_distance() -> int:
    """(fork, Q576) ``MISMATCH_DISTANCE`` 现在的设置值."""
    return live("scraping.cover_mismatch_distance", MISMATCH_DISTANCE)


@dataclass(frozen=True)
class CoverFacts:
    """一张封面的比较依据."""

    width: int
    height: int
    hashes: tuple[int, ...]
    """整张的哈希在前; 横图还有右半张的."""

    @property
    def short_side(self) -> int:
        return min(self.width, self.height)


def _dhash(image: Image.Image) -> int:
    small = image.convert("L").resize((HASH_WIDTH, HASH_HEIGHT), Image.Resampling.LANCZOS)
    pixels = small.tobytes()
    bits = 0
    for row in range(HASH_HEIGHT):
        for col in range(HASH_WIDTH - 1):
            left = pixels[row * HASH_WIDTH + col]
            right = pixels[row * HASH_WIDTH + col + 1]
            bits = (bits << 1) | (1 if left > right else 0)
    return bits


def read_cover(path: Path) -> CoverFacts | None:
    """读一张图的尺寸与哈希; 读不出 (损坏 / 非图片) 返回 ``None``."""
    try:
        with Image.open(path) as opened:
            opened.load()
            width, height = opened.size
            hashes = [_dhash(opened)]
            if height > 0 and width / height >= WIDE_RATIO:
                hashes.append(_dhash(opened.crop((width // 2, 0, width, height))))
    except Exception:
        return None
    return CoverFacts(width, height, tuple(hashes))


def hamming(a: int, b: int) -> int:
    return (a ^ b).bit_count()


def distance(a: CoverFacts, b: CoverFacts) -> int:
    """两张图的差异 (0 ~ 64): 各视图配对里最小的汉明距离."""
    return min(hamming(x, y) for x in a.hashes for y in b.hashes)
