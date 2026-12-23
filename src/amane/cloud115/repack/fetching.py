"""把 115 上的一份 (一个文件, 或一组分卷) 下载到本机并解开. 重新打包与取回本机共用.

这一份的问题抛 ``OriginalTrouble``; 登录失效、风控、连不上原样抛出.
"""

from __future__ import annotations

import asyncio
import threading
from contextlib import contextmanager
from typing import TYPE_CHECKING

from ...db.cloud115_models import Cloud115OriginalProblem
from ...library.rar import RarError, locate_rar
from ...media.packs import in_thread
from ..api import Cloud115Error, LoginLost, Throttled, Unreachable
from ..rar_headers import RarHeaderError
from ..transfer.download import run_together
from .inspect import OriginalTrouble
from .originals import Cloud115Packing, local_name
from .unpack import unpack_rar, unpack_zip

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable, Generator, Sequence
    from pathlib import Path

    from ...config import DiscardConfig
    from ..rar_headers import HeaderReader
    from ..transfer.courier import Courier, RemoteFile

_TRIES = 3
_VOLUMES = 3
"""一份的分卷同时下几个: 115 限制每个文件的连接数, 只下一个占不满下载名额."""


@contextmanager
def blamed(problem: Cloud115OriginalProblem) -> Generator[None]:
    """115 拒绝了这一份的某一步 (不是登录、风控、断网): 记成这一份的问题."""
    try:
        yield
    except LoginLost, Throttled, Unreachable:
        raise
    except Cloud115Error as exc:
        raise OriginalTrouble(problem, str(exc)) from None


async def has_size(path: Path, size: int | None) -> bool:
    def check() -> bool:
        return path.is_file() and path.stat().st_size == size

    return await asyncio.to_thread(check)


async def download_one(
    courier: Courier, source: RemoteFile, target: Path, *, sleep: Callable[[float], Awaitable[None]]
) -> None:
    """已经下好的不再下."""
    if await has_size(target, source.size):  # 核对过 SHA-1 才会改成这个名字
        return
    for left in reversed(range(_TRIES)):
        try:
            with blamed(Cloud115OriginalProblem.BAD_DOWNLOAD):
                await courier.download(source, target)
        except OriginalTrouble:
            if not left:
                raise
            await sleep(5.0)
        else:
            return


async def download_parts(
    courier: Courier,
    sources: Sequence[RemoteFile],
    packing: Cloud115Packing,
    folder: Path,
    *,
    sleep: Callable[[float], Awaitable[None]],
) -> list[Path]:
    """按次序下载到 ``folder``. 压缩包换成短名 (``local_name``), 没打包的视频照原名."""
    targets = [folder / (item.name if packing is Cloud115Packing.BARE else local_name(item.name)) for item in sources]
    together = asyncio.Semaphore(_VOLUMES)

    async def fetch(source: RemoteFile, target: Path) -> None:
        async with together:
            await download_one(courier, source, target, sleep=sleep)

    await run_together(fetch(source, target) for source, target in zip(sources, targets, strict=True))
    return targets


async def open_parts(
    packing: Cloud115Packing,
    first: Path,
    dest: Path,
    *,
    config: DiscardConfig,
    read_headers: HeaderReader,
    passwords: Sequence[str] = (),
) -> None:
    """解开别人打的压缩包. ``first`` 是第一卷, ``dest`` 是空文件夹. ``passwords`` 比设置里的先试."""
    stop = threading.Event()
    if packing is Cloud115Packing.ZIP:
        await in_thread(stop, unpack_zip, first, dest, cancel=stop)
        return
    if packing is not Cloud115Packing.RAR:
        raise OriginalTrouble(Cloud115OriginalProblem.UNSUPPORTED, "解不开的压缩格式")
    await in_thread(
        stop,
        unpack_rar,
        first,
        dest,
        exe=_rar_program(config),
        passwords=[*passwords, *config.known_passwords()],
        encrypted=await _encrypted(first, read_headers),
        cancel=stop,
    )


async def _encrypted(first: Path, read_headers: HeaderReader) -> bool:
    async def read(start: int, length: int) -> bytes:
        return await asyncio.to_thread(_read_at, first, start, length)

    try:
        return (await read_headers(read, first.stat().st_size)).encrypted
    except RarHeaderError as exc:
        raise OriginalTrouble(Cloud115OriginalProblem.BAD_ARCHIVE, str(exc)) from None


def _read_at(path: Path, start: int, length: int) -> bytes:
    with path.open("rb") as handle:
        handle.seek(start)
        return handle.read(length)


def _rar_program(config: DiscardConfig) -> str:
    try:
        return locate_rar(config.rar_path)
    except RarError as exc:
        raise OriginalTrouble(Cloud115OriginalProblem.PACK_FAILED, str(exc)) from exc
