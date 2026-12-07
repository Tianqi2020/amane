"""判断封面是否为 DVD 封套扫描图: 背面 + 书脊 + 正面横向展开, 自动裁切海报以此为前提.

规则只看两项: 宽高比, 以及预计书脊两侧是否有贯穿上下的竖向接缝. 比例相符但找不到接缝的
(画面跨书脊连续、书脊与封面同色) 判为拿不准; 竖版的视为只有正面; 其余比例判定不是封套.
"""

from enum import StrEnum
from pathlib import Path

import numpy as np
import structlog
from PIL import Image, ImageOps

logger = structlog.get_logger()

# DVD 封套 = 2 × 正面 (≈0.70) + 书脊 (≈0.07), 常见扫描图 800x538 ≈ 1.49. 上下限放宽到能容下
# 扫描白边与加厚书脊, 同时排除 16:9 (1.78) 与 4:3 (1.33) 的剧照.
JACKET_RATIO_MIN = 1.40
JACKET_RATIO_MAX = 1.60
# 宽高比不超过 正面比例 × 此值 的竖版图视为只有正面: 从右侧裁切几乎等于原图.
_FRONT_RATIO_SLACK = 1.15

# 判接缝前统一缩到此高度: 阈值与图像分辨率无关, 也省掉大图的计算量.
_ANALYSIS_HEIGHT = 320
# 只统计中间这部分行: 扫描白边与上下标题条会让贯穿的接缝在两端断开.
_ROW_MARGIN = 0.1
# 相邻像素灰度差超过此值记为该行在此处有边缘.
_EDGE_THRESHOLD = 12.0
# 接缝须在多少比例的行上都有边缘; 照片里的物体轮廓很少能贯穿整幅高度.
_SEAM_MIN_COVERAGE = 0.6
# 接缝的覆盖率还要比其它列的高位 (90 分位) 高出这么多, 排除竖条纹之类处处都像接缝的画面.
_SEAM_MIN_MARGIN = 0.25
# 在预计接缝位置左右各搜索图宽的这个比例, 容下比例误差与扫描白边造成的偏移.
_SEAM_SEARCH = 0.04


class CoverKind(StrEnum):
    JACKET = "jacket"
    UNCERTAIN = "uncertain"
    FRONT = "front"
    NOT_JACKET = "not_jacket"
    UNREADABLE = "unreadable"


def is_front_shape(size: tuple[int, int], *, poster_ratio: float) -> bool:
    """竖版、宽高比接近正面的图: 可以直接当海报."""
    width, height = size
    return width > 0 and height > 0 and width / height <= poster_ratio * _FRONT_RATIO_SLACK


def _load_gray(path: Path) -> np.ndarray | None:
    try:
        with Image.open(path) as src:
            img = ImageOps.exif_transpose(src)
            width, height = img.size
            if width <= 0 or height <= 0:
                return None
            scale = _ANALYSIS_HEIGHT / height
            gray = img.convert("L").resize((max(1, round(width * scale)), _ANALYSIS_HEIGHT), Image.Resampling.BOX)
            return np.asarray(gray, dtype=np.float32)
    except Exception as e:
        logger.debug("cover load failed", path=str(path), error=str(e))
        return None


def _column_coverage(gray: np.ndarray) -> np.ndarray:
    """每条列间边界上有边缘的行占比. 下标 x 表示第 x 与第 x+1 列之间.

    取相邻两条边界的较大值: 缩放会把一条锐利接缝摊到两个像素上.
    """
    rows = gray.shape[0]
    margin = int(rows * _ROW_MARGIN)
    body = gray[margin : rows - margin]
    edges = np.abs(np.diff(body, axis=1)) > _EDGE_THRESHOLD
    widened = edges.copy()
    widened[:, 1:] |= edges[:, :-1]
    return widened.mean(axis=0)


def _has_seam(coverage: np.ndarray, expected: list[float]) -> bool:
    """在预计的接缝位置附近是否有一条明显强于其它列的竖向边缘."""
    width = coverage.shape[0]
    radius = max(2, round(width * _SEAM_SEARCH))
    in_window = np.zeros(width, dtype=bool)
    for x in expected:
        center = round(x)
        in_window[max(0, center - radius) : min(width, center + radius + 1)] = True
    if not in_window.any() or in_window.all():
        return False
    peak = float(coverage[in_window].max())
    baseline = float(np.quantile(coverage[~in_window], 0.9))
    return peak >= _SEAM_MIN_COVERAGE and peak - baseline >= _SEAM_MIN_MARGIN


def assess_cover(path: Path, *, poster_ratio: float) -> CoverKind:
    """``poster_ratio`` 是正面的宽高比, 用来推算书脊两侧接缝的位置."""
    gray = _load_gray(path)
    if gray is None:
        return CoverKind.UNREADABLE
    height, width = gray.shape
    if is_front_shape((width, height), poster_ratio=poster_ratio):
        return CoverKind.FRONT
    if not JACKET_RATIO_MIN <= width / height <= JACKET_RATIO_MAX:
        return CoverKind.NOT_JACKET
    front = height * poster_ratio
    # 书脊左缘 = 背面右缘, 书脊右缘 = 正面左缘.
    if _has_seam(_column_coverage(gray), [front, width - front]):
        return CoverKind.JACKET
    return CoverKind.UNCERTAIN
