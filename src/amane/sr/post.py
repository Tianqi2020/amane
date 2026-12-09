"""超分产物的后处理: 缩放到目标倍数, 并按配置的质量重新编码.

ncnn 工具只会按模型的原生倍率放大, 且 jpg 质量由工具自定. 这里统一把产物落成
``输入尺寸 × outscale`` 的目标大小 (Lanczos), 并按 ``jpeg_quality`` 编码, 结果与所用工具无关.
"""

from pathlib import Path

from PIL import Image

_FORMATS = {"jpg": "JPEG", "png": "PNG", "webp": "WEBP"}


def finalize_output(
    source: Path, intermediate: Path, output: Path, *, outscale: int, output_format: str, jpeg_quality: int
) -> None:
    """把工具产出的 PNG 中间件 ``intermediate`` 落成最终文件 ``output``: 尺寸不是 ``source × outscale`` 就用 Lanczos
    缩放, 再按 ``output_format`` 编码 (jpg / webp 用 ``jpeg_quality``, jpg / png 开 optimize).

    失败抛 ``OSError`` / ``ValueError``, 由调用方按超分失败处理.
    """
    with Image.open(source) as src:
        target = (src.width * outscale, src.height * outscale)
    fmt = _FORMATS[output_format]
    with Image.open(intermediate) as img:
        img.load()
        work = img.resize(target, Image.Resampling.LANCZOS) if img.size != target else img
        if fmt == "JPEG" and work.mode not in ("RGB", "L"):
            work = work.convert("RGB")
        params: dict = {}
        if fmt in ("JPEG", "WEBP"):
            params["quality"] = jpeg_quality
        if fmt in ("JPEG", "PNG"):
            params["optimize"] = True
        work.save(output, fmt, **params)
