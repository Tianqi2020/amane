"""番号与文件名: 标题里的番号匹配、目录名与文件名清洗."""

from __future__ import annotations

import re
from pathlib import PurePosixPath, PureWindowsPath
from urllib.parse import quote

from ..crawlers.parsing import NumberMatch, number_match, prefix_digits
from ..javlibrary_sync.codes import number_key

__all__ = [
    "content_disposition",
    "number_key",
    "safe_dir_name",
    "safe_filename",
    "subtitle_download_name",
    "title_matches_number",
]

#: 标题里的「字母前缀 + 数字」片段 (可带开头的数字段, 如 ``1sdde00733``); 前后不能紧贴字母数字 (数字在后面不得再延续, 所以 ``SSIS-96`` 对不上 ``SSIS-961``).
_TITLE_CODE = re.compile(r"(?<![A-Za-z0-9])(?:\d{1,3})?(?P<label>[A-Za-z]{1,10})[ _-]?(?P<digits>\d{1,7})(?!\d)")
_TOKEN = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]*")


def title_matches_number(title: str, number: str) -> bool:
    """帖子标题里是否含有这个番号 (容许 ``SSIS-961`` / ``ssis00961`` / ``SSIS961`` 几种写法).

    走项目通用的番号比对 (``crawlers.parsing``): 形如「字母前缀 + 数字」的番号按前缀与数值比 (补零不计, 开头的数字段不计),
    其余形态 (欧美日期号、FC2 等) 逐个词元走 ``number_match``.
    """
    if not title or not number.strip():
        return False
    wanted = prefix_digits(number)
    if wanted is not None:
        label, value = wanted
        return any(
            match["label"].upper() == label and int(match["digits"]) == value for match in _TITLE_CODE.finditer(title)
        )
    return any(number_match(token.strip("._-"), number) is NumberMatch.EXACT for token in _TOKEN.findall(title))


_UNSAFE = re.compile(r'[\x00-\x1f<>:"/\\|?*]+')
_WINDOWS_RESERVED = frozenset(
    {"con", "prn", "aux", "nul", *(f"com{i}" for i in range(1, 10)), *(f"lpt{i}" for i in range(1, 10))}
)


def safe_filename(name: str, *, fallback: str = "file", max_length: int = 120) -> str:
    """只取文件名 (basename), 去掉路径分隔符、``..``、控制字符与 Windows 不允许的字符; 清洗后为空时用 ``fallback``."""
    base = PureWindowsPath(PurePosixPath(name.replace("\\", "/")).name).name if name else ""
    cleaned = _UNSAFE.sub("_", base).strip(" .")
    if cleaned in {"", ".", ".."}:
        cleaned = fallback
    stem, dot, ext = cleaned.rpartition(".")
    if (dot and stem.casefold() in _WINDOWS_RESERVED) or (not dot and cleaned.casefold() in _WINDOWS_RESERVED):
        cleaned = f"_{cleaned}"
    if len(cleaned) > max_length:
        stem, dot, ext = cleaned.rpartition(".")
        cleaned = (stem[: max_length - len(ext) - 1] + "." + ext) if dot and len(ext) < 10 else cleaned[:max_length]
    return cleaned


def safe_dir_name(value: str) -> str:
    """番号或帖子 id 用作目录名: 同 ``safe_filename`` 的清洗, 且不含点号开头."""
    return safe_filename(value, fallback="_").lstrip(".") or "_"


def subtitle_download_name(number: str, stored: str, library_stem: str | None) -> str:
    """字幕下载时建议的文件名: 片库里有这个番号的影片就用它的视频文件名 (不含后缀) + 字幕原后缀 (Emby 自动挂上), 否则用规范番号 + 后缀.

    ``stored`` 是磁盘上的字幕文件路径 (只取后缀). 结果经 ``safe_filename`` 清洗.
    """
    suffix = PurePosixPath(stored.replace("\\", "/")).suffix.casefold() or ".srt"
    key = number_key(number)
    stem = safe_filename(library_stem, fallback=key) if library_stem and library_stem.strip() else key
    return safe_filename(f"{stem}{suffix}", fallback=f"{key}{suffix}")


def content_disposition(name: str) -> str:
    """``attachment`` 的 ``Content-Disposition`` 头: ASCII 名直接写 ``filename``, 含非 ASCII 字符另给 RFC 5987 的 ``filename*`` (UTF-8 百分号编码)."""
    fallback = (
        "".join(ch if ch.isascii() and ch not in '"\\;' and ch.isprintable() else "_" for ch in name) or "download"
    )
    header = f'attachment; filename="{fallback}"'
    if not name.isascii():
        header += f"; filename*=UTF-8''{quote(name, safe='')}"
    return header
