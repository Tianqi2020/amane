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
    assert len(a.hashes) == 2 and len(b.hashes) == 1
    assert distance(a, b) < MISMATCH_DISTANCE // 2


def test_unreadable_file_gives_none(tmp_path: Path) -> None:
    bad = tmp_path / "bad.jpg"
    bad.write_bytes(b"not an image")
    assert read_cover(bad) is None
    assert read_cover(tmp_path / "missing.jpg") is None
