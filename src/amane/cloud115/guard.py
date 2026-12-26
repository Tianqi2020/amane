"""复制归档方式下发给 115 的最后一道闸: 归档文件夹与云下载文件夹以外不移动、改名、删除、新建.

整理清单本来就不列这样的步骤; 这里按请求实际指向的路径再拦一次, 定不出路径的也拦. 例外只有用 ``allow`` 明说的几种.
移动方式下原样放行.
"""

from __future__ import annotations

from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from typing import TYPE_CHECKING

from ..db.repos.cloud115 import ROOT_ID, child_path
from .api import Rejected

if TYPE_CHECKING:
    from collections.abc import Callable, Generator

    from ..config.manager import Cloud115Config
    from ..db.repository import Repository
    from .api import Account, Cloud115Api, Page, RecycledEntry


class OutsideArchive(Rejected):
    """请求要改归档文件夹以外的东西, 没有发出去."""


@dataclass
class Allowance:
    """这一小段里额外放行的."""

    folders: set[str] = field(default_factory=set)
    """可以在这些路径新建文件夹, 或复制文件进去 (只限这一层)."""
    ids: set[str] = field(default_factory=set)
    """可以改名、删除的文件与文件夹 (本软件自己做出来的)."""
    trees: tuple[str, ...] = ()
    """这些文件夹及其下什么都可以 (本软件自己的云下载文件夹)."""
    restore: bool = False


_ALLOWED: ContextVar[Allowance | None] = ContextVar("cloud115_allowed", default=None)


@contextmanager
def allow(allowance: Allowance) -> Generator[Allowance]:
    token = _ALLOWED.set(allowance)
    try:
        yield allowance
    finally:
        _ALLOWED.reset(token)


def _under(path: str, folder: str) -> bool:
    return path.startswith(f"{folder}/")


def _zone(cfg: Cloud115Config) -> list[str]:
    zone = [f"/{cfg.archive_root}"]
    cloud = cfg.cloud_folder.rstrip("/")
    # 云下载文件夹设得包住了要整理的文件夹时不算: 那里面是用户的东西.
    if cloud and not any(path == cloud or _under(path, cloud) for path in cfg.include_paths):
        zone.append(cloud)
    return zone


class GuardedApi:
    def __init__(self, inner: Cloud115Api, repo: Repository, config: Callable[[], Cloud115Config]) -> None:
        self._inner = inner
        self._repo = repo
        self._config = config
        self._seen: dict[str, tuple[str, str]] = {}
        """本次列到、建出来、改过的项: id → (上级 id, 名字)."""

    # --- 路径 ---

    async def _path(self, file_id: str) -> str | None:
        names: list[str] = []
        current = file_id
        while current != ROOT_ID:
            known = self._seen.get(current)
            if known is None:
                row = await self._repo.cloud115_file(current)
                if row is None:
                    return None
                return "/".join([row.path, *reversed(names)])
            current = known[0]
            names.append(known[1])
        return "/" + "/".join(reversed(names))

    def _inside(self, path: str | None, file_id: str) -> bool:
        """可以改名、移动、删除的东西."""
        allowed = _ALLOWED.get()
        if allowed is not None and file_id in allowed.ids:
            return True
        if path is None:
            return False
        if allowed is not None and any(path == tree or _under(path, tree) for tree in allowed.trees):
            return True
        return any(_under(path, folder) for folder in _zone(self._config()))

    def _receives(self, path: str | None) -> bool:
        """可以放东西进去的文件夹."""
        if path is None:
            return False
        allowed = _ALLOWED.get()
        if allowed is not None and (
            path in allowed.folders or any(path == t or _under(path, t) for t in allowed.trees)
        ):
            return True
        return any(path == folder or _under(path, folder) for folder in _zone(self._config()))

    def _makes(self, path: str | None) -> bool:
        """可以新建的文件夹: 放得进东西的, 与通向它们的上级."""
        if self._receives(path):
            return True
        return path is not None and any(_under(folder, path) for folder in _zone(self._config()))

    def _refuse(self, ok: bool, what: str, path: str | None, file_id: str) -> None:
        if not ok and self._config().archive_mode != "move":
            raise OutsideArchive(f"复制归档方式下不动归档文件夹以外的东西: 没有{what} {path or file_id}")

    # --- 读 ---

    async def account(self) -> Account:
        return await self._inner.account()

    async def list_page(self, dir_id: str, offset: int, limit: int) -> Page:
        page = await self._inner.list_page(dir_id, offset, limit)
        for entry in page.entries:
            self._seen[entry.id] = (dir_id, entry.name)
        return page

    async def recycled(self, offset: int, limit: int) -> list[RecycledEntry]:
        return await self._inner.recycled(offset, limit)

    async def close(self) -> None:
        await self._inner.close()

    # --- 写 ---

    async def mkdir(self, parent_id: str, name: str) -> str:
        parent = await self._path(parent_id)
        path = child_path(parent, name) if parent is not None else None
        self._refuse(self._makes(path), "新建文件夹", path, name)
        made = await self._inner.mkdir(parent_id, name)
        self._seen[made] = (parent_id, name)
        return made

    async def move(self, file_id: str, to_dir_id: str) -> None:
        source, target = await self._path(file_id), await self._path(to_dir_id)
        self._refuse(self._inside(source, file_id), "移动", source, file_id)
        self._refuse(self._receives(target), "移动到", target, to_dir_id)
        await self._inner.move(file_id, to_dir_id)
        if (known := self._seen.get(file_id)) is not None:
            self._seen[file_id] = (to_dir_id, known[1])

    async def copy(self, file_id: str, to_dir_id: str) -> None:
        target = await self._path(to_dir_id)
        self._refuse(self._receives(target), "复制到", target, to_dir_id)
        await self._inner.copy(file_id, to_dir_id)

    async def rename(self, file_id: str, name: str) -> None:
        path = await self._path(file_id)
        self._refuse(self._inside(path, file_id), "改名", path, file_id)
        await self._inner.rename(file_id, name)
        if (known := self._seen.get(file_id)) is not None:
            self._seen[file_id] = (known[0], name)

    async def delete(self, file_id: str) -> None:
        path = await self._path(file_id)
        self._refuse(self._inside(path, file_id), "删除", path, file_id)
        await self._inner.delete(file_id)

    async def restore(self, recycle_id: str) -> None:
        allowed = _ALLOWED.get()
        self._refuse(allowed is not None and allowed.restore, "还原回收站里的", None, recycle_id)
        await self._inner.restore(recycle_id)
