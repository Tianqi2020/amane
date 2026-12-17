"""封面核对的图像比较: dHash 距离、横图取右半张、读不出的图."""

import random
from pathlib import Path

from PIL import Image

from amane.media.cover_hash import MISMATCH_DISTANCE, distance, read_cover


def _noise(seed: int, size: tuple[int, int]) -> Image.Image:
    rng = random.Random(seed)
    image = Image.new("RGB", size)
    # 低频块状图案: 缩放后仍能保留结构 (纯随机噪声缩小后都趋于灰色, 不好比).
    block = 16
    for x in range(0, size[0], block):
        for y in range(0, size[1], block):
            color = (rng.randrange(256), rng.randrange(256), rng.randrange(256))
            image.paste(color, (x, y, x + block, y + block))
    return image


def _save(image: Image.Image, path: Path) -> Path:
    image.save(path, "JPEG", quality=92)
    return path


def test_same_picture_in_other_size_is_close(tmp_path: Path) -> None:
    base = _noise(1, (800, 538))
    a = read_cover(_save(base, tmp_path / "a.jpg"))
    b = read_cover(_save(base.resize((400, 269)), tmp_path / "b.jpg"))
    assert a is not None and b is not None
    assert distance(a, b) < MISMATCH_DISTANCE // 2


def test_different_pictures_are_far(tmp_path: Path) -> None:
    a = read_cover(_save(_noise(1, (800, 538)), tmp_path / "a.jpg"))
    b = read_cover(_save(_noise(2, (800, 538)), tmp_path / "b.jpg"))
    assert a is not None and b is not None
    assert distance(a, b) >= MISMATCH_DISTANCE


def test_front_only_cover_matches_the_right_half_of_a_jacket(tmp_path: Path) -> None:
    jacket = _noise(3, (800, 538))
    front = jacket.crop((400, 0, 800, 538))
    a = read_cover(_save(jacket, tmp_path / "jacket.jpg"))
    b = read_cover(_save(front, tmp_path / "front.jpg"))
    assert a is not None and b is not None
    assert len(a.hashes) == 3 and len(b.hashes) == 1
    assert distance(a, b) < MISMATCH_DISTANCE // 2


def test_unreadable_file_gives_none(tmp_path: Path) -> None:
    bad = tmp_path / "bad.jpg"
    bad.write_bytes(b"not an image")
    assert read_cover(bad) is None
    assert read_cover(tmp_path / "missing.jpg") is None


def _wide_pair(tmp_path: Path) -> tuple[Path, Path, Path]:
    """封套扫描图 (正面在右半) 与宽屏重排版 (同一块正面在中间, 两侧是别的剧照), 外加无关的宽图."""
    front = _noise(3, (800, 1000))
    jacket = Image.new("RGB", (1400, 1000))
    jacket.paste(_noise(4, (700, 1000)), (0, 0))
    jacket.paste(front.resize((700, 1000)), (700, 0))
    layout = Image.new("RGB", (1600, 1000))
    layout.paste(_noise(5, (400, 1000)), (0, 0))
    layout.paste(front, (400, 0))
    layout.paste(_noise(6, (400, 1000)), (1200, 0))
    other = _noise(9, (1500, 1000))
    return (
        _save(jacket, tmp_path / "jacket.jpg"),
        _save(layout, tmp_path / "layout.jpg"),
        _save(other, tmp_path / "o.jpg"),
    )


def test_jacket_front_matches_center_of_wide_layout(tmp_path: Path) -> None:
    jacket_path, layout_path, other_path = _wide_pair(tmp_path)
    jacket, layout, other = read_cover(jacket_path), read_cover(layout_path), read_cover(other_path)
    assert jacket is not None and layout is not None and other is not None
    assert distance(jacket, layout) < MISMATCH_DISTANCE // 2  # 同一块正面, 版式不同
    assert distance(jacket, other) >= MISMATCH_DISTANCE and distance(layout, other) >= MISMATCH_DISTANCE


def test_different_aspect_ratio_alone_is_not_enough(tmp_path: Path) -> None:
    """只有宽高比不同 (不是同一块构图) 的两张不相干的图仍然差别很大: 阈值没有放松."""
    a = read_cover(_save(_noise(1, (1609, 1080)), tmp_path / "a.jpg"))
    b = read_cover(_save(_noise(2, (800, 565)), tmp_path / "b.jpg"))
    assert a is not None and b is not None
    assert distance(a, b) >= MISMATCH_DISTANCE


def test_cross_layout_comparison_needs_an_aspect_ratio_gap(tmp_path: Path) -> None:
    """宽高比相差不到 CROSS_LAYOUT_RATIO_GAP 的两张图版式相同, 中间半张不与右半张互比; 相差够了才比."""
    front = _noise(3, (800, 1000))

    def jacket(width: int) -> Image.Image:
        image = Image.new("RGB", (width, 1000))
        image.paste(_noise(4, (width - width // 2, 1000)), (0, 0))
        image.paste(front.resize((width // 2, 1000)), (width - width // 2, 0))
        return image

    def layout(width: int) -> Image.Image:
        side = (width - width // 2) // 2
        image = Image.new("RGB", (width, 1000))
        image.paste(_noise(5, (side, 1000)), (0, 0))
        image.paste(front.resize((width // 2, 1000)), (side, 0))
        image.paste(_noise(6, (width - side - width // 2, 1000)), (side + width // 2, 0))
        return image

    near_a = read_cover(_save(jacket(1600), tmp_path / "ja.jpg"))
    near_b = read_cover(_save(layout(1620), tmp_path / "lb.jpg"))  # 宽高比 1.60 / 1.62: 差 0.02, 不跨版式比
    far_b = read_cover(_save(layout(1500), tmp_path / "lc.jpg"))  # 1.60 / 1.50: 差 0.10, 跨版式比
    assert near_a is not None and near_b is not None and far_b is not None
    assert distance(near_a, near_b) >= MISMATCH_DISTANCE
    assert distance(near_a, far_b) < MISMATCH_DISTANCE // 2
