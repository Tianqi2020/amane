"""判断封面是否为 DVD 封套扫描图 (背面 + 书脊 + 正面横向展开), 自动裁切海报以此为前提.

只看宽高比: 封套扫描图恒为 800x535~538 一类的比例, 来源错给的剧照与宣传图是 16:9 或其它比例.
比例相符的图不再看画面内容; 书脊接缝之类的像素特征在跨书脊连续的封面上找不到, 会误伤正常封面.
"""

from enum import StrEnum
from pathlib import Path

from .images import probe_oriented_size

# DVD 封套 = 2 × 正面 (≈0.70) + 书脊 (≈0.07), 常见扫描图 800x538 ≈ 1.49. 上下限放宽到能容下
# 扫描白边与加厚书脊, 同时排除 16:9 (1.78) 与 4:3 (1.33) 的剧照.
JACKET_RATIO_MIN = 1.40
JACKET_RATIO_MAX = 1.60
# 宽高比不超过 正面比例 × 此值 的竖版图视为只有正面: 从右侧裁切几乎等于原图.
_FRONT_RATIO_SLACK = 1.15


class CoverKind(StrEnum):
    JACKET = "jacket"
    FRONT = "front"
    NOT_JACKET = "not_jacket"
    UNREADABLE = "unreadable"


def is_front_shape(size: tuple[int, int], *, poster_ratio: float) -> bool:
    """竖版、宽高比接近正面的图: 可以直接当海报."""
    width, height = size
    return width > 0 and height > 0 and width / height <= poster_ratio * _FRONT_RATIO_SLACK


def assess_cover(path: Path, *, poster_ratio: float) -> CoverKind:
    """按 EXIF 转正后的尺寸判定; ``poster_ratio`` 是正面的宽高比."""
    size = probe_oriented_size(path)
    if size is None:
        return CoverKind.UNREADABLE
    if is_front_shape(size, poster_ratio=poster_ratio):
        return CoverKind.FRONT
    width, height = size
    if JACKET_RATIO_MIN <= width / height <= JACKET_RATIO_MAX:
        return CoverKind.JACKET
    return CoverKind.NOT_JACKET
