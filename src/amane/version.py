from __future__ import annotations

from importlib.metadata import version

PACKAGE_NAME = "amane"


def _read_version() -> str:
    try:
        return version(PACKAGE_NAME)
    except Exception:
        return "unknown"


_VERSION = _read_version()
"""(fork) 进程启动时读一次: 运行中更新依赖会让现查的读法抛错, 把正在跑的任务带崩."""


def get_version() -> str:
    """启动时读到的已安装包版本 (``pyproject.toml`` → dist-info); 读不到是 ``unknown``."""
    return _VERSION
