"""(fork) 由本程序下载的外部程序: 从 GitHub 发布页下载, 核对 SHA-256 后放进 ``{data_dir}/tools/<名称>/<版本>/``.

- 每个程序有一个项目实测过的固定版本, 校验值写在代码里. 用户可以更新到更新的版本, 校验值取发布页给出的.
- 各版本各占一个文件夹: 更新不影响正在运行的进程, 退回只改记录.
- 项目固定的版本不低于用户选用的版本时, 使用项目固定的版本.
"""

from __future__ import annotations

import asyncio
import fnmatch
import gzip
import os
import platform
import shutil
import sys
import weakref
import zipfile
import zlib
from contextlib import suppress
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING

import structlog
from packaging.version import InvalidVersion, Version

from .base import DependencyError
from .fetch import FetchError
from .records import read_records, tools_dir

if TYPE_CHECKING:
    from collections.abc import Mapping

    from .fetch import Fetch, Progress

logger = structlog.get_logger()


class ProgramError(DependencyError):
    """下载不到、内容不对或放不进数据文件夹. 内容直接给用户看."""


def _arch() -> str:
    """本机架构的规范写法."""
    # (fork, Q630) 函数内导入: ``amane.sr`` 的包初始化会反过来导入本模块, 顶层导入在先导入本模块时成环
    from ..sr.tool import normalize_arch

    return normalize_arch(platform.machine())


@dataclass(frozen=True, slots=True)
class Asset:
    """一个平台的官方包."""

    name: str
    """发布页上的文件名, ``{version}`` 处填版本号."""
    sha256: str = ""
    """固定版本的校验值; 没有固定版本时为空."""
    files: Mapping[str, str] = field(default_factory=dict)
    """zip 里要取的文件: 保存的文件名 → 包里路径的通配写法, 各自只能对上一个. 空 = 包里只有一个程序."""
    whole: bool = False
    """整个 zip 都要 (程序离不开旁边的文件). 只有一层顶层文件夹时去掉它."""
    executable: str = ""
    """(fork, Q630) 主程序在包里的相对位置, 仅 ``whole``; 给了它就原样保留目录结构, 并给整个目录加上可执行权限."""


@dataclass(frozen=True, slots=True)
class Release:
    """要安装的一个版本."""

    version: str
    url: str
    sha256: str


@dataclass(frozen=True, slots=True)
class GithubProgram:
    name: str
    """依赖项的 id, 也是文件夹名."""
    repo: str
    version: str
    """项目实测过的固定版本; 空 = 没有, 平时用用户自己安装的或别处下载的那一份."""
    assets: Mapping[tuple[str, str], Asset]
    """(``sys.platform``, 架构) → 官方包."""
    tag: str = "v{version}"
    binary: str = ""
    """程序的文件名, 不带后缀; 空 = 与 ``name`` 相同."""

    @property
    def executable(self) -> str:
        binary = self.binary or self.name
        return f"{binary}.exe" if sys.platform == "win32" else binary

    @property
    def supported(self) -> bool:
        """这台机器有没有官方包."""
        return (sys.platform, _arch()) in self.assets

    def asset(self) -> Asset:
        machine = platform.machine()
        found = self.assets.get((sys.platform, _arch()))
        if found is None:
            raise ProgramError(f"{self.name} 没有适合这台机器的版本: {sys.platform} {machine}")
        return found

    def pinned(self) -> Release:
        asset = self.asset()
        if not self.version or not asset.sha256:
            raise ProgramError(f"{self.name} 没有项目固定的版本")
        name, tag = asset.name.format(version=self.version), self.tag.format(version=self.version)
        return Release(self.version, f"https://github.com/{self.repo}/releases/download/{tag}/{name}", asset.sha256)

    def folder(self, data_dir: Path, version: str) -> Path:
        """(fork, Q630) 一个版本占用的文件夹."""
        return tools_dir(data_dir) / self.name / version

    def path(self, data_dir: Path, version: str) -> Path:
        asset = self.assets.get((sys.platform, _arch()))
        inside = asset.executable if asset is not None else ""
        return self.folder(data_dir, version) / (inside or self.executable)

    def owns(self, data_dir: Path, exe: str | None) -> bool:
        """正在运行的程序是不是本程序下载的某个版本."""
        folder = os.path.normcase(os.path.realpath(tools_dir(data_dir) / self.name))
        return exe is not None and Path(os.path.normcase(os.path.realpath(exe))).is_relative_to(folder)

    def updated(self, data_dir: Path) -> str | None:
        """(同步) 用户更新到的版本; 没有更新过、文件不在了或不比固定版本新时为空."""
        version = read_records(data_dir).choice(self.name).version
        if not version or not self.path(data_dir, version).is_file():
            return None
        return version if not self.version or is_newer(version, self.version) else None

    def updated_path(self, data_dir: Path) -> Path | None:
        """(同步) 用户更新到的版本的程序位置."""
        version = self.updated(data_dir)
        return self.path(data_dir, version) if version else None


def is_newer(candidate: str, current: str) -> bool:
    """任一侧认不出版本号时按「不是更新」处理."""
    try:
        return Version(candidate) > Version(current)
    except InvalidVersion:
        return False


_LOCKS: weakref.WeakKeyDictionary[asyncio.AbstractEventLoop, asyncio.Lock] = weakref.WeakKeyDictionary()
"""几处同时要用时只下载一次."""


def _lock() -> asyncio.Lock:
    loop = asyncio.get_running_loop()
    lock = _LOCKS.get(loop)
    if lock is None:
        lock = _LOCKS[loop] = asyncio.Lock()
    return lock


def _ignore(_done: int, _total: int | None) -> None:
    pass


async def ensure_program(program: GithubProgram, data_dir: Path, fetch: Fetch) -> Path:
    """现在使用的版本的程序位置; 还没有就下载固定版本."""
    path = await asyncio.to_thread(program.updated_path, data_dir) or program.path(data_dir, program.version)
    if await asyncio.to_thread(path.is_file):
        return path
    return await install(program, program.pinned(), data_dir, fetch)


async def install(
    program: GithubProgram, release: Release, data_dir: Path, fetch: Fetch, progress: Progress = _ignore
) -> Path:
    """下载、核对并放好一个版本, 已有时直接返回. 不改变现在使用哪个版本."""
    asset = program.asset()
    path = program.path(data_dir, release.version)
    async with _lock():
        # (fork, Q616) 上次被强杀留下的半截下载与解包: 别的版本的也一并清掉
        await asyncio.to_thread(_remove_leftovers, program, data_dir)
        if await asyncio.to_thread(path.is_file):
            return path
        logger.info("downloading program", program=program.name, version=release.version, url=release.url)
        folder = program.folder(data_dir, release.version)  # (fork, Q630)
        archive = folder.with_name(f"{release.version}.download")
        try:
            await asyncio.to_thread(archive.parent.mkdir, parents=True, exist_ok=True)
            found = await fetch.file(release.url, archive, progress)
            if found != release.sha256:
                raise ProgramError(
                    f"下载的 {program.name} {release.version} 与官方的校验值不一致, 没有使用: 多半是下载被代理或网关改过"
                )
            await asyncio.to_thread(_unpack, archive, folder, path, asset)
        except FetchError as exc:
            raise ProgramError(
                f"下载 {program.name} {release.version} 失败 ({exc}). 要能访问 github.com: 检查网络或全局代理后再试"
            ) from None
        except OSError as exc:
            raise ProgramError(f"{program.name} 放不进数据文件夹: {exc.strerror or type(exc).__name__}") from None
        finally:
            with suppress(OSError):
                await asyncio.to_thread(archive.unlink, missing_ok=True)
        logger.info("program ready", program=program.name, version=release.version, path=str(path))
    return path


_LEFTOVERS = (".download", ".partial")


async def sweep_leftovers(program: GithubProgram, data_dir: Path) -> list[str]:
    """(fork, Q616) 清掉半截的下载 / 解包, 返回被打断的版本号. 正在下载的由同一把锁保护."""
    async with _lock():
        return await asyncio.to_thread(_remove_leftovers, program, data_dir)


def _remove_leftovers(program: GithubProgram, data_dir: Path) -> list[str]:
    """(同步) 须持有 ``_lock``: 持锁时不会有进行中的下载."""
    versions: set[str] = set()
    with suppress(OSError):
        for entry in list((tools_dir(data_dir) / program.name).iterdir()):
            if entry.suffix not in _LEFTOVERS:
                continue
            if entry.is_dir():
                shutil.rmtree(entry, ignore_errors=True)
            else:
                with suppress(OSError):
                    entry.unlink(missing_ok=True)
            if not entry.exists():
                versions.add(entry.name.removesuffix(entry.suffix))
    return sorted(versions)


def remove(program: GithubProgram, data_dir: Path, version: str) -> None:
    """(同步) 删除一个版本; 正在运行而删不掉的留着."""
    shutil.rmtree(program.folder(data_dir, version), ignore_errors=True)


def _unpack(archive: Path, folder: Path, path: Path, asset: Asset) -> None:
    """(同步) 先放进临时文件夹再整个改名, 中断时不留下半套文件."""
    partial = folder.with_name(f"{folder.name}.partial")
    inside = path.relative_to(folder)  # (fork, Q630)
    shutil.rmtree(partial, ignore_errors=True)
    partial.mkdir(parents=True)
    try:
        if zipfile.is_zipfile(archive):
            if asset.whole:
                _unzip_whole(archive, partial, unwrap=not asset.executable)
            else:
                _unzip(archive, partial, asset.files or {path.name: "*.exe"})
        else:
            with gzip.open(archive) as packed, (partial / path.name).open("wb") as out:
                shutil.copyfileobj(packed, out)
        if not (partial / inside).is_file():
            raise zipfile.BadZipFile("包里没有程序")
        for file in partial.rglob("*") if asset.executable else partial.iterdir():
            file.chmod(0o755)
        shutil.rmtree(folder, ignore_errors=True)
        partial.rename(folder)
    except EOFError, zlib.error, gzip.BadGzipFile, zipfile.BadZipFile:
        raise ProgramError(f"{path.stem} 的压缩包打不开: 不完整或格式不对") from None
    finally:
        shutil.rmtree(partial, ignore_errors=True)


def _unzip(archive: Path, folder: Path, files: Mapping[str, str]) -> None:
    with zipfile.ZipFile(archive) as packed:
        names = packed.namelist()
        for target, pattern in files.items():
            matches = [name for name in names if fnmatch.fnmatch(name.lower(), pattern.lower())]
            if len(matches) != 1:
                raise zipfile.BadZipFile(f"{pattern} 要有且只有一个")
            with packed.open(matches[0]) as source, (folder / target).open("wb") as out:
                shutil.copyfileobj(source, out)


def _unzip_whole(archive: Path, folder: Path, *, unwrap: bool = True) -> None:
    with zipfile.ZipFile(archive) as packed:
        packed.extractall(folder)
    top = list(folder.iterdir())
    if unwrap and len(top) == 1 and top[0].is_dir():
        inner = top[0].rename(folder / f"{top[0].name}.unwrap")
        for entry in inner.iterdir():
            entry.rename(folder / entry.name)
        inner.rmdir()
