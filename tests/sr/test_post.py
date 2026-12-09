"""超分后处理: 原生倍率的 PNG 中间件落成目标倍数与质量; 目标倍数选择 (run_scale)."""

import random
from pathlib import Path
from typing import Literal

import pytest
from PIL import Image

from amane.config import SrConfig
from amane.sr import SrPreset, build_args, run_scale
from amane.sr.post import finalize_output


def _noisy(path: Path, size: tuple[int, int], fmt: str) -> None:
    rnd = random.Random(1)
    img = Image.new("RGB", size)
    img.putdata([(rnd.randrange(256), rnd.randrange(256), rnd.randrange(256)) for _ in range(size[0] * size[1])])
    img.save(path, fmt)


@pytest.mark.parametrize(("outscale", "expected"), [(2, (200, 120)), (3, (300, 180)), (4, (400, 240))])
def test_lanczos_to_target_scale(tmp_path: Path, outscale: int, expected: tuple[int, int]) -> None:
    src, mid, out = tmp_path / "in.jpg", tmp_path / "mid.png", tmp_path / "out.jpg"
    Image.new("RGB", (100, 60), "blue").save(src)
    Image.new("RGB", (400, 240), "green").save(mid)  # 模型原生 4 倍

    finalize_output(src, mid, out, outscale=outscale, output_format="jpg", jpeg_quality=92)

    with Image.open(out) as img:
        assert img.format == "JPEG" and img.size == expected


def test_jpeg_quality_controls_size(tmp_path: Path) -> None:
    src, mid = tmp_path / "in.png", tmp_path / "mid.png"
    Image.new("RGB", (50, 50), "blue").save(src)
    _noisy(mid, (200, 200), "PNG")
    low, high = tmp_path / "low.jpg", tmp_path / "high.jpg"

    finalize_output(src, mid, low, outscale=4, output_format="jpg", jpeg_quality=60)
    finalize_output(src, mid, high, outscale=4, output_format="jpg", jpeg_quality=95)

    assert low.stat().st_size < high.stat().st_size


def test_webp_and_png_outputs(tmp_path: Path) -> None:
    src, mid = tmp_path / "in.png", tmp_path / "mid.png"
    Image.new("RGBA", (10, 10), "blue").save(src)
    Image.new("RGBA", (40, 40), "green").save(mid)
    for fmt, name in (("webp", "WEBP"), ("png", "PNG"), ("jpg", "JPEG")):  # 带 alpha 的 jpg 先转 RGB
        out = tmp_path / f"out.{fmt}"
        finalize_output(src, mid, out, outscale=4, output_format=fmt, jpeg_quality=90)
        with Image.open(out) as img:
            assert img.format == name and img.size == (40, 40)


@pytest.mark.parametrize(
    ("preset", "outscale", "expected"),
    [
        (SrPreset.REALESR_PHOTO_4X, 2, 4),  # 不用 -s 2 配 x4plus (实测图块错位)
        (SrPreset.REALESR_PHOTO_4X, 3, 4),
        (SrPreset.REALESR_PHOTO_4X, 4, 4),
        (SrPreset.WAIFU_PHOTO_2X, 2, 2),
        (SrPreset.WAIFU_PHOTO_2X, 3, 4),
        (SrPreset.WAIFU_PHOTO_2X, 4, 4),
    ],
)
def test_run_scale_and_intermediate_png(preset: SrPreset, outscale: Literal[2, 3, 4], expected: int) -> None:
    assert run_scale(preset, outscale) == expected
    args = build_args(Path("a.jpg"), Path("b.png"), SrConfig(preset=preset, outscale=outscale, output_format="jpg"))
    assert args[args.index("-s") + 1] == str(expected)
    assert args[args.index("-f") + 1] == "png"  # 中间件一律 PNG, 最终格式由 Pillow 编码
