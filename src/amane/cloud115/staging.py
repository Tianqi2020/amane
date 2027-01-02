"""归档文件夹里的「打包暂存」: 本机的包先传到这里, 核对过大小与 SHA-1 再移到影片的文件夹.

重新打包和传输服务同时在跑, 会给同一部片起出同一个包名. 暂存里的名字因此带上是哪一件传的 (``staged_name``), 归位时改回包名;
只删自己传的: 带着自己这个记号的, 或记录里自己改过名 (改了名没能移走) 的.
"""

from __future__ import annotations

import asyncio
import re
from typing import TYPE_CHECKING

from ..db.cloud115_models import (
    Cloud115JobStatus,
    Cloud115Op,
    Cloud115OpKind,
    Cloud115OpReason,
    Cloud115OpStatus,
    Cloud115OriginalStatus,
)
from .api import ROOT_ID, Entry, Rejected
from .classify import MAX_NAME_BYTES
from .scan import ensure_folder, list_all
from .scope import STAGING

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable, Collection
    from pathlib import Path

    from ..db.repository import Repository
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


_MARK = re.compile(r" ~([jr])(\d+)(?:\.[^.~ ]*)?$")
"""``staged_name`` 加的记号: 传输的件 (j) 或重新打包的原档 (r)."""


async def _claimed(repo: Repository, entry: Entry, kind: str, owner: int) -> bool:
    """记号上那一件还要不要这个包."""
    if kind == "j":
        job = await repo.cloud115_job(owner)
        return job is not None and job.status not in (Cloud115JobStatus.DONE, Cloud115JobStatus.CANCELED)
    row = await repo.cloud115_original(owner)
    if row is None:
        return False
    settled = (Cloud115OriginalStatus.VERIFIED, Cloud115OriginalStatus.PACKED, Cloud115OriginalStatus.IGNORED)
    return row.remote_id == entry.id or row.status not in settled  # 记录指着它的一律留着


async def _staging_entries(api: Cloud115Api, scope: Scope, page_size: int) -> tuple[str, list[Entry]] | None:
    """(只读) 暂存文件夹的 id 与内容; 还没有这个文件夹返回 ``None``, 不建."""
    folder = ROOT_ID
    for name in scope.staging.strip("/").split("/"):
        entries = await list_all(api, folder, page_size)
        found = next((e for e in entries if e.is_dir and e.name == name), None)
        if found is None:
            return None
        folder = found.id
    return folder, await list_all(api, folder, page_size)


async def _orphans(repo: Repository, entries: Collection[Entry]) -> list[Entry]:
    """(fork, Q511) 带着本程序的记号、没有哪一件认领的包. 没有记号的一律不算: 认不出是不是别人放的."""
    found: list[Entry] = []
    for entry in entries:
        if entry.is_dir or (mark := _MARK.search(entry.name)) is None:
            continue
        if not await _claimed(repo, entry, mark[1], int(mark[2])):
            found.append(entry)
    return sorted(found, key=lambda e: e.name)


async def staging_orphans(api: Cloud115Api, repo: Repository, scope: Scope, page_size: int) -> list[Entry]:
    listed = await _staging_entries(api, scope, page_size)
    return [] if listed is None else await _orphans(repo, listed[1])


async def delete_staging_orphans(
    api: Cloud115Api, repo: Repository, scope: Scope, page_size: int, ids: Collection[str]
) -> list[str]:
    """把用户确认的孤立包删进 115 回收站, 返回删掉的 id. 删前现列现核对, 不是孤立包的不删."""
    listed = await _staging_entries(api, scope, page_size)
    if listed is None:
        return []
    folder_id, entries = listed
    wanted = set(ids)
    deleted: list[str] = []
    for entry in await _orphans(repo, entries):
        if entry.id not in wanted:
            continue
        op = await repo.cloud115_add_op(
            Cloud115Op(
                batch=0,
                kind=Cloud115OpKind.DELETE.value,
                reason=Cloud115OpReason.STAGING_ORPHAN.value,
                file_id=entry.id,
                name_before=entry.name,
                parent_before=folder_id,
                path_before=f"{scope.staging}/{entry.name}",
                size=entry.size,
                sha1=entry.sha1,
                status=Cloud115OpStatus.PENDING.value,
            )
        )
        assert op.id is not None
        try:
            await api.delete(entry.id)
        except Rejected:  # 确实没删成
            await repo.cloud115_drop_op(op.id)
            continue
        await repo.cloud115_confirm_op(op.id, file_id=entry.id)
        deleted.append(entry.id)
    return deleted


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
