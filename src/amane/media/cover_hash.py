"""封面核对 (落盘前确认): 感知哈希比较各站封面、判低清、与本地已有图片比对. 只读, 同步函数, 调用方放进线程.

哈希用 dHash (9x8 灰度, 相邻像素左亮于右记 1, 共 64 位), 只依赖 Pillow; 差异用汉明距离.
横图 (封套扫描图, 正面在右半) 同时取右半张的哈希, 比较时取各视图配对里最小的距离, 免得整张封套对只有正面的图被判成差别很大.
横图另取中间半张 (宽屏重排版式: 正面在中间, 两侧是剧照): 封套扫描图的右半张 (正面) 与宽屏版的中间半张是同一块构图, 只让这一对互比
(``_best``; 且只在两张图宽高比相差不小于 ``CROSS_LAYOUT_RATIO_GAP`` 时才比), 阈值不放松. 试过先把两张图居中裁到统一宽高比再缩成同样大小: 对 SDDE-733 这组真实图片没有改善 (宽高比之外是版式不同),
而且不相干的片被判成相近的对数增加, 没有采用.
水印 (javdb 封面中央的「javdb.com」) 不处理: 9x8 的缩略灰度哈希几乎看不见这行细字 (同一张图带水印与不带水印的距离是 0); 试过把水印区域填灰再比,
区域盖住封面中央的内容, 距离反而更大, 没有采用.
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

from PIL import Image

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


@dataclass(frozen=True)
class CoverFacts:
    """一张封面的比较依据."""

    width: int
    height: int
    hashes: tuple[int, ...]
    """整张的哈希在前; 横图还有右半张与中间半张."""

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


def _views(image: Image.Image) -> list[int]:
    width, height = image.size
    hashes = [_dhash(image)]
    if height > 0 and width / height >= WIDE_RATIO:
        hashes.append(_dhash(image.crop((width // 2, 0, width, height))))
        hashes.append(_dhash(image.crop((width // 4, 0, width - width // 4, height))))
    return hashes


def read_cover(path: Path) -> CoverFacts | None:
    """读一张图的尺寸与哈希; 读不出 (损坏 / 非图片) 返回 ``None``."""
    try:
        with Image.open(path) as opened:
            opened.load()
            width, height = opened.size
            hashes = _views(opened)
    except Exception:
        return None
    return CoverFacts(width, height, tuple(hashes))


def hamming(a: int, b: int) -> int:
    return (a ^ b).bit_count()


_SAME_LAYOUT_PAIRS = ((0, 0), (0, 1), (1, 0), (1, 1))
_CROSS_LAYOUT_PAIRS = ((2, 1), (1, 2))

CROSS_LAYOUT_RATIO_GAP = 0.05
"""两张图的宽高比相差不小于它, 才让中间半张与对方的右半张互比 (跨版式). 宽高比几乎相同的两张图版式也相同, 不用跨版式比:
700 部抽样 (不同片的配对) 里, 不加门槛时距离低于 16 的错对数从 254 升到 300, 加门槛后 256, 同片对上的只丢了 5 对里的 1 对 (DOCD-062).
SDDE-733 的主选图与 javdb / 本地图宽高比相差 0.07, 加门槛后仍能对上."""


def _aspect(facts: CoverFacts) -> float:
    return facts.width / facts.height if facts.height > 0 else 0.0


def _best(a: CoverFacts, b: CoverFacts) -> int:
    """可以互比的视图配对 (整张 0 / 右半 1 / 中间 2) 里最小的汉明距离: 中间半张只与对方的右半张比, 不与整张、中间比
    (那样不相干的片的误判对数多出近一半), 且只在宽高比相差 ``CROSS_LAYOUT_RATIO_GAP`` 以上时才比."""
    pairs = _SAME_LAYOUT_PAIRS
    if abs(_aspect(a) - _aspect(b)) >= CROSS_LAYOUT_RATIO_GAP:
        pairs = pairs + _CROSS_LAYOUT_PAIRS
    return min(hamming(a.hashes[i], b.hashes[j]) for i, j in pairs if i < len(a.hashes) and j < len(b.hashes))


def distance(a: CoverFacts, b: CoverFacts) -> int:
    """两张图的差异 (0 ~ 64): 可互比的视图配对里最小的汉明距离."""
    return _best(a, b)
