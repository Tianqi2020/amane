"""(fork) 删文件夹进系统回收站; 回收不了 (不是 Windows、网络盘、路径过长、调用失败) 就挪进数据目录, 绝不直接删."""

import ctypes
import shutil
import sys
from datetime import UTC, datetime
from pathlib import Path

import structlog

logger = structlog.get_logger()

_MAX_SHELL_PATH = 250


def _system_trash(path: Path) -> bool:
    """放进回收站返回 True. 只在本机固定盘上做: 别处系统会直接永久删而不提示."""
    if sys.platform != "win32":
        return False
    from ctypes import wintypes  # 只在 Windows 上用

    full = str(path.resolve())
    longest = max((len(str(p)) for p in path.resolve().rglob("*")), default=len(full))
    if longest > _MAX_SHELL_PATH or ctypes.windll.kernel32.GetDriveTypeW(path.resolve().anchor) != 3:
        return False

    class FileOp(ctypes.Structure):
        _fields_ = (
            ("hwnd", wintypes.HWND),
            ("wFunc", wintypes.UINT),
            ("pFrom", wintypes.LPCWSTR),
            ("pTo", wintypes.LPCWSTR),
            ("fFlags", wintypes.WORD),
            ("fAnyOperationsAborted", wintypes.BOOL),
            ("hNameMappings", ctypes.c_void_p),
            ("lpszProgressTitle", wintypes.LPCWSTR),
        )

    # FO_DELETE; 可撤销 | 不问 | 不出进度框 | 不弹错误框
    op = FileOp(wFunc=3, pFrom=full + "\0", fFlags=0x40 | 0x10 | 0x4 | 0x400)
    code = ctypes.windll.shell32.SHFileOperationW(ctypes.byref(op))
    return code == 0 and not op.fAnyOperationsAborted and not path.exists()


def discard_tree(path: Path, data_dir: Path) -> str:
    """返回给人看的去处."""
    if _system_trash(path):
        return "系统回收站"
    target = data_dir / "trash" / f"{datetime.now(UTC):%Y%m%d%H%M%S%f}-{path.name}"
    target.parent.mkdir(parents=True, exist_ok=True)
    shutil.move(path, target)
    logger.info("moved to data dir trash", path=str(path), target=str(target))
    return str(target)
