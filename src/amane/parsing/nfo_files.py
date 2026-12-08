"""旧 NFO 的备份命名. 纯路径函数, 不做 I/O; 旧 NFO 来源 (读) 与整理时的备份 / 还原 (写) 共用同一规则."""

from pathlib import Path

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
