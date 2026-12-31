"""归档文件夹里的「打包暂存」: 本机的包先传到这里, 核对过大小与 SHA-1 再移到影片的文件夹.

重新打包和传输服务同时在跑, 会给同一部片起出同一个包名. 暂存里的名字因此带上是哪一件传的 (``staged_name``), 归位时改回包名;
只删自己传的: 带着自己这个记号的, 或记录里自己改过名 (改了名没能移走) 的.
"""

from __future__ import annotations

import asyncio
from typing import TYPE_CHECKING

from .api import ROOT_ID, Entry, Rejected
from .classify import MAX_NAME_BYTES
from .scan import ensure_folder, list_all
from .scope import STAGING

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable, Collection
    from pathlib import Path

    from .api import Cloud115Api
    from .scope import Scope
    from .transfer.courier import Courier

_TRIES = 3
_SETTLE_WAITS = (3.0, 10.0, 30.0)
"""传完以后 115 的列表里还没有这个文件时, 再列之前等的秒数."""


def staged_name(name: str, owner: str) -> str:
    """``owner`` 那一件把叫 ``name`` 的包传到暂存文件夹时用的名字; 超过 115 的上限时截短包名."""
    stem, dot, suffix = name.rpartition(".")
    if not stem:
        stem, dot, suffix = name, "", ""
    tail = f" ~{owner}{dot}{suffix}"
    head = stem.encode()[: MAX_NAME_BYTES - len(tail.encode())].decode(errors="ignore")
    return f"{head}{tail}"


class Staging:
    def __init__(
        self,
        api: Cloud115Api,
        courier: Courier,
        scope: Scope,
        page_size: int,
        *,
        remote: asyncio.Lock,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
    ) -> None:
        """``remote``: 列目录、建文件夹、移动、删除一次一个; 所有用同一个连接的共用 (``connection.Connection.remote``)."""
        self._api = api
        self._courier = courier
        self._scope = scope
        self._page_size = page_size
        self._remote = remote
        self._sleep = sleep
        self._id: str | None = None

    async def folder_id(self) -> str:
        """调用方已持有 ``remote``."""
        if self._id is None:
            root, _ = await ensure_folder(self._api, ROOT_ID, self._scope.archive.strip("/"), self._page_size)
            self._id, _ = await ensure_folder(self._api, root, STAGING, self._page_size)
        return self._id

    async def listed(self, file_id: str) -> Entry | None:
        """暂存文件夹里的这个文件. 调用方已持有 ``remote``."""
        entries = await list_all(self._api, await self.folder_id(), self._page_size)
        return next((entry for entry in entries if entry.id == file_id), None)

    async def entry(self, file_id: str) -> Entry | None:
        async with self._remote:
            return await self.listed(file_id)

    async def _uploaded(self, name: str, mine: str, size: int, sha1: str, ours: Collection[str]) -> Entry | None:
        """叫 ``mine`` 的那一份; 没有时认改过名还没移走的: 叫 ``name`` 且内容一样, 或 id 在 ``ours`` 里. 别的同名文件不算."""
        async with self._remote:
            entries = await list_all(self._api, await self.folder_id(), self._page_size)
        if (own := next((entry for entry in entries if entry.name == mine), None)) is not None:
            return own
        named = [e for e in entries if e.name == name]
        same = next((e for e in named if (e.size, e.sha1) == (size, sha1)), None)
        return same or next((e for e in named if e.id in ours), None)

    async def put(
        self, pack: Path, name: str, *, owner: str, size: int, sha1: str, ours: Collection[str] = ()
    ) -> Entry:
        """把要叫 ``name`` 的包传上去, 返回暂存里的那一项 (名字多半带着 ``owner``). 上次已经传完的不再传, 没传对的换掉.

        只删 ``owner`` 自己传的; ``ours``: 它以前改过名的文件 id (操作记录里的). 几次都对不上抛 ``Rejected``.
        """
        mine = staged_name(name, owner)
        entry = await self._uploaded(name, mine, size, sha1, ours)
        for _ in range(_TRIES):
            if entry is not None and (entry.size, entry.sha1) == (size, sha1):
                return entry
            async with self._remote:
                if entry is not None:  # 走到这里的一定是自己传的
                    await self._api.delete(entry.id)
                folder_id = await self.folder_id()
            await self._courier.upload(pack, folder_id=folder_id, name=mine, sha1=sha1)
            entry = await self._uploaded(name, mine, size, sha1, ours)
            for wait in _SETTLE_WAITS:
                if entry is not None and entry.sha1:
                    break
                await self._sleep(wait)
                entry = await self._uploaded(name, mine, size, sha1, ours)
        if entry is not None and (entry.size, entry.sha1) == (size, sha1):
            return entry
        raise Rejected("115 上的大小或 SHA-1 和本机的包不一致")
