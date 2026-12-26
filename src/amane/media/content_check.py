"""(fork) 下载内容是不是一个完好的文件: 网页 / 播放列表当成图片或视频存下来的、下载被截断的图片.

只认有把握的情况: 开头是 HTML (或播放列表) 的一律不是图片与视频; 文件头认得出是图片的, 再要求整张能解码.
其余认不出的字节不在这里判 (调用方按原有规则处理).
"""

from __future__ import annotations

from pathlib import Path
from typing import ClassVar

from PIL import Image

from .file_type import sniff_head

__all__ = [
    "DEFECT_PLAYLIST",
    "DEFECT_TRUNCATED",
    "DEFECT_WEB_PAGE",
    "ImageRejected",
    "content_defect",
    "gray_tail",
    "quick_defect",
]

DEFECT_WEB_PAGE = "web_page"
DEFECT_PLAYLIST = "playlist"
DEFECT_TRUNCATED = "truncated"


class ImageRejected(ValueError):
    """用户给的图不能存: ``code`` 给界面挑文案, 消息是中文说明."""

    _MESSAGES: ClassVar[dict[str, str]] = {
        "image_truncated": "图片不完整 (文件只有一部分), 没有导入",
        "image_gray_tail": "图片下半部分是一整片灰色, 多半没传完整, 没有导入",
        "image_web_page": "这是一个网页, 不是图片, 没有导入",
        "image_unrecognized": "不是可识别的图片文件, 没有导入",
    }

    def __init__(self, code: str) -> None:
        super().__init__(self._MESSAGES[code])
        self.code = code


_HEAD = 512
_GRAY = (128, 128)
_GRAY_ROWS = 16
_TAILS = {"image/jpeg": b"\xff\xd9", "image/png": b"IEND\xaeB`\x82", "image/gif": b";"}
_TAIL_WINDOW = 64


def _head(path: Path) -> bytes:
    with path.open("rb") as handle:
        return handle.read(_HEAD)


def _text_defect(head: bytes) -> str | None:
    text = head.removeprefix(b"\xef\xbb\xbf").lstrip().lower()
    if text.startswith((b"<!doctype html", b"<html", b"<head")):
        return DEFECT_WEB_PAGE
    if text.startswith(b"#extm3u"):
        return DEFECT_PLAYLIST
    return None


def _decodes(path: Path) -> bool:
    """认得出是图片 (打得开) 而解不完的才算坏; 打不开的不在这里判."""
    try:
        image = Image.open(path)
    except Exception:  # 各插件对坏数据抛出的异常类型不一致
        return True
    try:
        with image:
            image.load()
    except Exception:
        return False
    return True


def content_defect(path: Path) -> str | None:
    """刚下载的文件: 返回缺陷名, 没有缺陷返回 ``None``. 图片整张解码."""
    head = _head(path)
    if (defect := _text_defect(head)) is not None:
        return defect
    mime = sniff_head(head[:16])
    if mime is not None and mime.startswith("image/") and mime != "image/avif" and not _decodes(path):
        return DEFECT_TRUNCATED
    return None


def quick_defect(path: Path) -> str | None:
    """存量体检用: 同 ``content_defect``, 但图片的结束标记在文件末尾的直接放过, 只有缺结束标记的才整张解码 (不把整库读一遍)."""
    head = _head(path)
    if (defect := _text_defect(head)) is not None:
        return defect
    mime = sniff_head(head[:16])
    tail = _TAILS.get(mime or "")
    if tail is None:
        return None
    with path.open("rb") as handle:
        handle.seek(0, 2)
        handle.seek(max(0, handle.tell() - _TAIL_WINDOW))
        if tail in handle.read():
            return None
    return None if _decodes(path) else DEFECT_TRUNCATED


def gray_tail(path: Path) -> bool:
    """JPEG 底部一整条正好是解码器补缺用的中灰 (128): 数据缺了后半截, 但带着结束标记, 解码不报错."""
    try:
        with Image.open(path) as image:
            if image.format != "JPEG" or image.width < _GRAY_ROWS or image.height < _GRAY_ROWS * 4:
                return False
            bottom = image.convert("RGB").crop((0, image.height - _GRAY_ROWS, image.width, image.height))
            return all(band == _GRAY for band in bottom.getextrema())
    except Exception:  # 解不开的由 content_defect 判
        return False
