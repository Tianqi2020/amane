"""归档文件夹里的「打包暂存」: 本机的包先传到这里, 核对过大小与 SHA-1 再移到影片的文件夹."""

from __future__ import annotations

import asyncio
from typing import TYPE_CHECKING

from .api import ROOT_ID, Entry, Rejected
from .scan import ensure_folder, list_all
from .scope import STAGING

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable
    from pathlib import Path

    from .api import Cloud115Api
    from .scope import Scope
    from .transfer.courier import Courier

_TRIES = 3
_SETTLE_WAITS = (3.0, 10.0, 30.0)
"""传完以后 115 的列表里还没有这个文件时, 再列之前等的秒数."""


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

    async def find(self, name: str) -> Entry | None:
        async with self._remote:
            entries = await list_all(self._api, await self.folder_id(), self._page_size)
        return next((entry for entry in entries if entry.name == name), None)

    async def put(self, pack: Path, name: str, *, size: int, sha1: str) -> Entry:
        """以 ``name`` 传上去. 上次已经传完的不再传, 没传对的换掉. 几次都对不上抛 ``Rejected``."""
        entry = await self.find(name)
        for _ in range(_TRIES):
            if entry is not None and (entry.size, entry.sha1) == (size, sha1):
                return entry
            async with self._remote:
                if entry is not None:
                    await self._api.delete(entry.id)
                folder_id = await self.folder_id()
            await self._courier.upload(pack, folder_id=folder_id, name=name, sha1=sha1)
            entry = await self.find(name)
            for wait in _SETTLE_WAITS:
                if entry is not None and entry.sha1:
                    break
                await self._sleep(wait)
                entry = await self.find(name)
        if entry is not None and (entry.size, entry.sha1) == (size, sha1):
            return entry
        raise Rejected("115 上的大小或 SHA-1 和本机的包不一致")
