"""(fork) 下载内容是不是一个完好的文件: 网页 / 播放列表当成图片或视频存下来的、下载被截断的图片.

只认有把握的情况: 开头是 HTML (或播放列表) 的一律不是图片与视频; 文件头认得出是图片的, 再要求整张能解码.
其余认不出的字节不在这里判 (调用方按原有规则处理).
"""

from __future__ import annotations

from pathlib import Path

from PIL import Image

from .file_type import sniff_head

__all__ = ["DEFECT_PLAYLIST", "DEFECT_TRUNCATED", "DEFECT_WEB_PAGE", "content_defect", "quick_defect"]

DEFECT_WEB_PAGE = "web_page"
DEFECT_PLAYLIST = "playlist"
DEFECT_TRUNCATED = "truncated"

_HEAD = 512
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
