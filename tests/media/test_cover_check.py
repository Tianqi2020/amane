"""测试封套扫描图判定 assess_cover. 尺寸取自用户媒体库与 DMM 的真实样例."""

from typing import TYPE_CHECKING

import pytest
from PIL import Image

from amane.media import CoverKind, assess_cover

if TYPE_CHECKING:
    from collections.abc import Callable
    from pathlib import Path

_POSTER_RATIO = 0.7


def _image(size: tuple[int, int], orientation: int | None = None) -> Callable[[Path], None]:
    def write(path: Path) -> None:
        img = Image.new("RGB", size, "blue")
        if orientation is None:
            img.save(path, format="JPEG")
            return
        exif = img.getexif()
        exif[0x0112] = orientation
        img.save(path, format="JPEG", exif=exif)

    return write


def _write_bytes(data: bytes) -> Callable[[Path], None]:
    def write(path: Path) -> None:
        path.write_bytes(data)

    return write


@pytest.mark.parametrize(
    ("write", "expected", "desc"),
    [
        (_image((800, 538)), CoverKind.JACKET, "DMM pl / 库内 fanart 常见尺寸"),
        (_image((800, 535)), CoverKind.JACKET, "略矮的封套扫描"),
        (_image((2184, 1468)), CoverKind.JACKET, "DMM 高清 pl"),
        (_image((860, 538)), CoverKind.JACKET, "加厚书脊 (1.60) 仍在范围内"),
        (_image((1920, 1080)), CoverKind.NOT_JACKET, "AIAV-001 的 DMM pl, 16:9"),
        (_image((800, 450)), CoverKind.NOT_JACKET, "16:9 剧照"),
        (_image((800, 600)), CoverKind.NOT_JACKET, "4:3 宣传图"),
        (_image((600, 600)), CoverKind.NOT_JACKET, "方图"),
        (_image((1200, 538)), CoverKind.NOT_JACKET, "超宽横幅"),
        (_image((147, 200)), CoverKind.FRONT, "DMM 旧作 ps 小图"),
        (_image((564, 800)), CoverKind.FRONT, "DMM 剧照首张 jp-1"),
        (_image((1032, 1468)), CoverKind.FRONT, "DMM 新作 ps 大图"),
        (_image((450, 800), orientation=6), CoverKind.NOT_JACKET, "存储为竖图, 按 EXIF 转正后是 16:9"),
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
