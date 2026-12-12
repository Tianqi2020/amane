"""旧 NFO 的备份命名. 纯路径函数, 不做 I/O; 旧 NFO 来源 (读) 与整理时的备份 / 还原 (写) 共用同一规则."""

import re
from pathlib import Path
from urllib.parse import unquote

NFO_SUFFIX = ".nfo"
NFO_BACKUP_SUFFIX = ".bak"


def nfo_backup_path(nfo_path: Path) -> Path:
    """``ABC-123.nfo`` → ``ABC-123.nfo.bak``: 保留 ``.nfo`` 以便看出原件类型, 媒体服务器不识别该后缀."""
    return nfo_path.with_name(nfo_path.name + NFO_BACKUP_SUFFIX)


def is_nfo_backup(path: Path) -> bool:
    return path.name.lower().endswith(NFO_SUFFIX + NFO_BACKUP_SUFFIX)


def is_nfo(path: Path) -> bool:
    """``.nfo`` 文件; ``.nfo.bak`` 备份不算."""
    return path.name.lower().endswith(NFO_SUFFIX)


MIRROR_MARK_RE = re.compile(r'<!-- amane-movie-nfo source="([^"]*)" -->')
"""Amane 写的 ``movie.nfo`` 副本第一行的标记 (见 ``media/movie_nfo.py``); 别的 NFO 没有."""


def mirror_source_name(data: bytes) -> str | None:
    """``movie.nfo`` 的内容里记的来源 NFO 文件名; 不是 Amane 写的副本时为 None."""
    match = MIRROR_MARK_RE.search(data[:2048].decode("utf-8", errors="ignore"))
    return unquote(match.group(1)) if match else None
