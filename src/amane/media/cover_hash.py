"""封面核对 (落盘前确认): 感知哈希比较各站封面、判低清、与本地已有图片比对. 只读, 同步函数, 调用方放进线程.

哈希用 dHash (9x8 灰度, 相邻像素左亮于右记 1, 共 64 位), 只依赖 Pillow; 差异用汉明距离.
横图 (封套扫描图, 正面在右半) 同时取右半张的哈希, 比较时取各视图配对里最小的距离, 免得整张封套对只有正面的图被判成差别很大.
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

from PIL import Image

HASH_WIDTH = 9
HASH_HEIGHT = 8
HASH_BITS = (HASH_WIDTH - 1) * HASH_HEIGHT

MISMATCH_DISTANCE = 24
"""汉明距离达到它算「差别很大」(64 位里无关的两张图期望约 32, 同一张图重新编码 / 轻微裁切一般在 10 以内)."""

LOW_RESOLUTION_SHORT_SIDE = 300
"""封面短边小于它 (像素) 记低清待审."""

WIDE_RATIO = 1.3
"""宽高比不小于它的图当封套扫描图, 另取右半张 (正面) 参与比较."""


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
