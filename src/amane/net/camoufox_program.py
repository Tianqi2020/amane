"""(fork, Q630) camoufox 浏览器本体: 固定版本与官方校验值, 以及启动时用哪一份.

- 下载、校验、试运行与退回由「依赖项」页管理 (``dependencies/items/camoufox.py``).
- 打包版只用「依赖项」页装的那一份, 从不让 camoufox 自己去下载; 源码运行没在依赖项页装过时照旧交给 camoufox.
- 本模块每处启动浏览器都要经过: ``AsyncCamoufox(**options, **launch_kwargs())``.
"""

from __future__ import annotations

import sys
from typing import TYPE_CHECKING

from ..dependencies.programs import Asset, GithubProgram, ProgramError
from ..dependencies.records import read_records

if TYPE_CHECKING:
    from pathlib import Path

_MAC_EXECUTABLE = "Camoufox.app/Contents/MacOS/camoufox"
_NAME = "camoufox-{version}"

# 版本要与 camoufox 包配套的那一个一致 (包里的 browser-pin.json), 升级包时一起改; 校验值取自该发布页.
CAMOUFOX = GithubProgram(
    name="camoufox",
    repo="daijro/camoufox",
    version="158.0.1-beta.41",
    assets={
        ("win32", "x86_64"): Asset(
            f"{_NAME}-win.x86_64.zip",
            "2644bd14f1cc345c768f6a70b576bcc87eb3d0bf0df54856d6fe0bbc3027515f",
            whole=True,
        ),
        ("darwin", "x86_64"): Asset(
            f"{_NAME}-mac.x86_64.zip",
            "1afd6caa1e82caa41a4f56d8519f673e36b0835700b1c9c904e78a84c5711f3a",
            whole=True,
            executable=_MAC_EXECUTABLE,
        ),
        ("darwin", "aarch64"): Asset(
            f"{_NAME}-mac.arm64.zip",
            "9038f86d666c9780b6fff199d488737b8596c01f24e3e517845a0ecfb0cf8add",
            whole=True,
            executable=_MAC_EXECUTABLE,
        ),
        ("linux", "x86_64"): Asset(
            f"{_NAME}-lin.x86_64.zip",
            "3f2eb1d0451fa58e45e43e55f5e6181565069791ae60c0574f0ceb1f01341c33",
            whole=True,
            executable="camoufox-bin",
        ),
        ("linux", "aarch64"): Asset(
            f"{_NAME}-lin.arm64.zip",
            "60e25f6eb95e13d9ec655bc02913d51057e669cb31542e6ace9d2190ab5380af",
            whole=True,
            executable="camoufox-bin",
        ),
    },
)

NOT_DOWNLOADED = "camoufox 浏览器本体还没下载, 请到「依赖项」页下载"

_data_dir: Path | None = None


def packaged() -> bool:
    """是不是打包版 (Windows / macOS 安装包)."""
    return bool(getattr(sys, "frozen", False))


def configure(data_dir: Path) -> None:
    """装配依赖项时告知数据目录."""
    global _data_dir
    _data_dir = data_dir


def active_version(data_dir: Path) -> str | None:
    """(同步) 依赖项页装好并试运行过的版本; 没有或文件不在了为空."""
    version = read_records(data_dir).choice(CAMOUFOX.name).version
    if not version or not CAMOUFOX.supported or not CAMOUFOX.path(data_dir, version).is_file():
        return None
    return version


def _active_path() -> Path | None:
    if _data_dir is None:
        return None
    version = active_version(_data_dir)
    return CAMOUFOX.path(_data_dir, version) if version else None


def browser_ready() -> bool:
    """打包版要装过浏览器本体才能启动; 源码运行时 camoufox 自己会下载."""
    return not packaged() or _active_path() is not None


def launch_kwargs() -> dict[str, str]:
    """传给 ``AsyncCamoufox`` 的浏览器位置. 打包版没装时抛 ``ProgramError``."""
    path = _active_path()
    if path is not None:
        return {"executable_path": str(path)}
    if packaged():
        raise ProgramError(NOT_DOWNLOADED)
    return {}


def package_fix() -> str:
    """缺浏览器引擎的 Python 包时怎么补."""
    if packaged():
        return "重新安装本程序 (安装包应当自带)"
    # 函数内导入: ``net.backends`` 依赖面大, 顶层导入会成环
    from .backends import BROWSER_EXTRA_FIX  # noqa: PLC0415  # 成环: net.backends 依赖面大

    return BROWSER_EXTRA_FIX
