"""(fork) 整理时 NFO 没写成: 把刚挪走的旧 NFO 放回原名, 给出用户看得懂的原因."""

from __future__ import annotations

from collections.abc import Sequence
from pathlib import Path

import structlog

from ..library import fsops
from ..utils.threads import in_thread
from ..write_errors import disk_reason
from .nfo_backup import NfoBackup

logger = structlog.get_logger()

_RETRY = "处理好后重新整理一次即可补写"


def nfo_backup_failed(nfo_path: Path, error: OSError) -> str:
    logger.error("nfo backup failed, nfo left untouched", path=str(nfo_path), error=str(error))
    return f"NFO 没写成: 原有的 NFO 备份不了, {disk_reason(error)}; 原 NFO 没有改动。{_RETRY}"


def _cause(failures: Sequence[Exception]) -> str:
    if not failures:
        return "原因见日志"
    error = failures[-1]
    return disk_reason(error) or f"NFO 内容生成出错 ({type(error).__name__}: {error})"


@in_thread
def undo_failed_nfo(
    nfo_path: Path, backup: NfoBackup, failures: Sequence[Exception], *, library_root: Path | None = None
) -> str:
    """返回这个文件的失败说明; 有挪走的旧 NFO 就放回原名."""
    message = f"NFO 没写成: {_cause(failures)}"
    moved = backup.moved_to
    if moved is not None:
        try:
            if nfo_path.exists():
                raise FileExistsError(nfo_path)
            fsops.move(moved, nfo_path, library_root=library_root, mover=fsops.rename)
            message += "; 原有的 NFO 已放回原名"
        except OSError as exc:
            logger.error("nfo backup could not be restored", backup=str(moved), path=str(nfo_path), error=str(exc))
            message += f"; 原有的 NFO 没能放回, 现在在 {moved}"
    return f"{message}。{_RETRY}"
