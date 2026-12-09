"""代码版本: 区分同一个包版本号下的不同提交.

取值顺序 (取到即止, 进程内只计算一次):

1. 环境变量 ``AMANE_BUILD_COMMIT`` (容器镜像构建时写入, 镜像内没有 git 仓库);
2. 打包版读取 ``amane/_build_commit.py`` (``scripts/write_build_info.py`` 在打包前生成, 不入库);
3. 源码运行时取 ``git rev-parse --short=12 HEAD``, 工作区有未提交改动时追加 ``+dirty``;
4. 都取不到时使用包版本号.

打包版 (``sys.frozen``) 不调用 git: 可执行文件所在目录与任何仓库无关.
"""

from __future__ import annotations

import importlib
import os
import subprocess
import sys
from functools import cache
from pathlib import Path

import structlog

from .version import get_version

logger = structlog.get_logger()

COMMIT_ENV = "AMANE_BUILD_COMMIT"
GENERATED_MODULE = "amane._build_commit"
"""``scripts/write_build_info.py`` 写出的模块, 只含常量 ``COMMIT``."""

_GIT_TIMEOUT_S = 5
_REPO_ROOT = Path(__file__).resolve().parents[2]
_DIRTY_SUFFIX = "+dirty"


def _git(*args: str) -> str | None:
    """在仓库根目录运行 git; 失败 (未安装、非仓库、超时) 返回 None."""
    try:
        done = subprocess.run(
            ["git", *args],
            cwd=_REPO_ROOT,
            capture_output=True,
            text=True,
            timeout=_GIT_TIMEOUT_S,
            check=False,
            creationflags=subprocess.CREATE_NO_WINDOW if sys.platform == "win32" else 0,
        )
    except OSError, subprocess.SubprocessError:
        return None
    return done.stdout.strip() if done.returncode == 0 else None


def git_commit_id() -> str | None:
    """当前检出的短提交号, 工作区有未提交改动 (含未跟踪文件) 时追加 ``+dirty``."""
    short = _git("rev-parse", "--short=12", "HEAD")
    if not short:
        return None
    status = _git("status", "--porcelain")
    return f"{short}{_DIRTY_SUFFIX}" if status else short


def _generated_commit() -> str | None:
    try:
        module = importlib.import_module(GENERATED_MODULE)
    except ImportError:
        return None
    commit = module.COMMIT
    return commit if isinstance(commit, str) and commit else None


@cache
def code_version() -> str:
    from_env = os.environ.get(COMMIT_ENV, "").strip()
    if from_env:
        return from_env
    resolved = _generated_commit() if getattr(sys, "frozen", False) else git_commit_id() or _generated_commit()
    if resolved:
        return resolved
    return get_version()
