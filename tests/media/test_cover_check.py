"""测试封套扫描图判定 assess_cover: 宽高比与书脊接缝."""

from typing import TYPE_CHECKING

import numpy as np
import pytest
from PIL import Image

from amane.media import CoverKind, assess_cover

if TYPE_CHECKING:
    from collections.abc import Callable
    from pathlib import Path

_POSTER_RATIO = 0.7


def _photo(width: int, height: int, seed: int) -> Image.Image:
    """平滑色块加细噪声, 近似照片: 有纹理, 但没有贯穿上下的直线."""
    rng = np.random.default_rng(seed)
    blocks = rng.integers(0, 256, (max(2, height // 40), max(2, width // 40), 3), dtype=np.uint8)
    smooth = np.asarray(Image.fromarray(blocks).resize((width, height), Image.Resampling.BICUBIC), dtype=np.int16)
    noisy = smooth + rng.integers(-6, 7, (height, width, 3))
    return Image.fromarray(np.clip(noisy, 0, 255).astype(np.uint8))


def _jacket(width: int = 800, height: int = 538) -> Image.Image:
    """背面 + 纯色书脊 + 正面, 正面宽 = height × 0.7."""
    front = int(height * _POSTER_RATIO)
    img = Image.new("RGB", (width, height))
    img.paste(_photo(front, height, 1), (0, 0))
    img.paste(Image.new("RGB", (width - 2 * front, height), (200, 30, 30)), (front, 0))
    img.paste(_photo(front, height, 2), (width - front, 0))
    return img


def _stripes() -> Image.Image:
    """处处都有贯穿上下的竖线, 接缝位置并不比其它列突出."""
    pixels = np.asarray(_photo(800, 538, 3)).copy()
    pixels[:, ::20] = 0
    return Image.fromarray(pixels)


def _save(img: Image.Image) -> Callable[[Path], None]:
    def write(path: Path) -> None:
        img.save(path, format="JPEG", quality=85)

    return write


def _write_bytes(data: bytes) -> Callable[[Path], None]:
    def write(path: Path) -> None:
        path.write_bytes(data)

    return write


def _exif_rotated_still(path: Path) -> None:
    """存成 900x1600 竖图、EXIF 标记需转 90°: 转正后是 16:9 剧照, 不能按存储尺寸判成竖版正面."""
    img = _photo(900, 1600, 4)
    exif = img.getexif()
    exif[0x0112] = 6
    img.save(path, format="JPEG", exif=exif)


@pytest.mark.parametrize(
    ("write", "expected", "desc"),
    [
        (_save(_jacket()), CoverKind.JACKET, "800x538 封套, 书脊两侧有接缝"),
        (_save(_jacket(1600, 1076)), CoverKind.JACKET, "高清封套, 阈值与分辨率无关"),
        (_save(_jacket(860, 538)), CoverKind.JACKET, "加厚书脊 (1.60) 仍在比例范围内"),
        (_save(_photo(800, 538, 5)), CoverKind.UNCERTAIN, "比例相符但画面跨书脊连续"),
        (_save(_stripes()), CoverKind.UNCERTAIN, "竖条纹处处像接缝, 不算找到书脊"),
        (_save(_photo(800, 450, 6)), CoverKind.NOT_JACKET, "16:9 剧照"),
        (_save(_photo(800, 600, 7)), CoverKind.NOT_JACKET, "4:3 宣传图"),
        (_save(_photo(600, 600, 8)), CoverKind.NOT_JACKET, "方图"),
        (_save(_photo(1200, 538, 9)), CoverKind.NOT_JACKET, "超宽横幅"),
        (_save(_photo(379, 538, 10)), CoverKind.FRONT, "竖版, 只有正面"),
        (_exif_rotated_still, CoverKind.NOT_JACKET, "按 EXIF 转正后再判比例"),
        (_write_bytes(b""), CoverKind.UNREADABLE, "空文件"),
        (_write_bytes(b"<html>404</html>"), CoverKind.UNREADABLE, "来源返回的错误页"),
    ],
)
def test_assess_cover(tmp_path: Path, write: Callable[[Path], None], expected: CoverKind, desc: str):
    path = tmp_path / "cover.jpg"
    write(path)
    assert assess_cover(path, poster_ratio=_POSTER_RATIO) is expected, desc


def test_assess_cover_missing_file(tmp_path: Path):
    assert assess_cover(tmp_path / "missing.jpg", poster_ratio=_POSTER_RATIO) is CoverKind.UNREADABLE


def test_assess_cover_seam_follows_poster_ratio(tmp_path: Path):
    """接缝位置由正面比例推算: 比例配错时找不到书脊, 只能判拿不准."""
    path = tmp_path / "cover.jpg"
    _jacket().save(path, format="JPEG", quality=85)
    assert assess_cover(path, poster_ratio=0.5) is CoverKind.UNCERTAIN
