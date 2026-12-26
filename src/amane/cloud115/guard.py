"""复制归档方式下发给 115 的最后一道闸: 归档文件夹与云下载文件夹以外不移动、改名、删除、新建.

整理清单本来就不列这样的步骤; 这里按请求实际指向的路径再拦一次, 定不出路径的也拦. 例外只有用 ``allow`` 明说的几种.
移动方式下原样放行.

路径只认现查的: 115 列目录的应答里带从根到该文件夹的完整链. 没查过或超过 ``FRESH_S`` 的, 写之前现列一次;
本地索引只用来提示「去列哪个文件夹」, 不当证据.
"""

from __future__ import annotations

import time
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from typing import TYPE_CHECKING

from ..db.repos.cloud115 import ROOT_ID, child_path
from .api import OutsideArchive, Rejected

FRESH_S = 600.0
"""现查的链最多用这么久."""
_PAGE = 1000

if TYPE_CHECKING:
    from collections.abc import Callable, Generator

    from ..config.manager import Cloud115Config
    from ..db.repository import Repository
    from .api import Account, Cloud115Api, Page, RecycledEntry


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


def read_only(cfg: Cloud115Config, path: str) -> bool:
    """复制归档方式下这个位置的东西不能移动、改名、删除."""
    return cfg.archive_mode != "move" and not any(_under(path, folder) for folder in _zone(cfg))


def _zone(cfg: Cloud115Config) -> list[str]:
    zone = [f"/{cfg.archive_root}"]
    cloud = cfg.cloud_folder.rstrip("/")
    # 云下载文件夹设得包住了要整理的文件夹时不算: 那里面是用户的东西.
    if cloud and not any(path == cloud or _under(path, cloud) for path in cfg.include_paths):
        zone.append(cloud)
    return zone


class GuardedApi:
    def __init__(
        self,
        inner: Cloud115Api,
        repo: Repository,
        config: Callable[[], Cloud115Config],
        *,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._inner = inner
        self._repo = repo
        self._config = config
        self._clock = clock
        self._dirs: dict[str, tuple[str, float]] = {}
        """文件夹 id → (现查链得到的路径, 时刻)."""
        self._items: dict[str, tuple[str, str, float]] = {}
        """列到、建出来、改过的项: id → (上级 id, 名字, 时刻)."""

    # --- 路径 ---

    def _fresh(self, at: float) -> bool:
        return self._clock() - at <= FRESH_S

    def _chain(self, trail: tuple[tuple[str, str], ...]) -> None:
        now, path, parent = self._clock(), "", ROOT_ID
        for node, name in trail:
            path = f"{path}/{name}"
            if (known := self._dirs.get(node)) is not None and known[0] != path:
                self._forget_below(node)  # 上级被搬走或改名: 下面记过的都不能再用
            self._dirs[node] = (path, now)
            self._items[node] = (parent, name, now)
            parent = node

    async def _dir(self, dir_id: str) -> str | None:
        """文件夹现在的路径; 定不出为空."""
        if dir_id == ROOT_ID:
            return "/"
        known = self._dirs.get(dir_id)
        if known is None or not self._fresh(known[1]):
            self._dirs.pop(dir_id, None)
            try:
                page = await self._inner.list_page(dir_id, 0, 1)
            except Rejected:
                return None
            if page.trail is None:
                return None
            self._chain(page.trail)
            known = self._dirs.get(dir_id)
        return known[0] if known is not None else None

    async def _listed(self, file_id: str) -> str | None:
        """``file_id`` 现在的上级文件夹 id; 现查的记录里没有就列它可能在的那个文件夹."""
        record = self._items.get(file_id)
        if record is not None and self._fresh(record[2]):
            return record[0]
        if record is not None:
            hint = record[0]
        else:
            row = await self._repo.cloud115_file(file_id)
            if row is None:
                return None
            hint = row.parent_id
        offset = 0
        try:
            while True:
                page = await self.list_page(hint, offset, _PAGE)
                offset += len(page.entries)
                if not page.entries or offset >= page.total:
                    break
        except Rejected:
            return None
        record = self._items.get(file_id)
        return record[0] if record is not None and self._fresh(record[2]) else None

    async def _path(self, file_id: str) -> str | None:
        """文件或文件夹现在的路径; 定不出为空."""
        if (known := self._dirs.get(file_id)) is not None and self._fresh(known[1]):
            return known[0]
        parent_id = await self._listed(file_id)
        if parent_id is None:
            return None
        parent = await self._dir(parent_id)
        return child_path(parent, self._items[file_id][1]) if parent is not None else None

    def _forget_below(self, file_id: str) -> None:
        """文件夹挪了或改名了: 它和它下面记过的路径都不能再用."""
        known = self._dirs.pop(file_id, None)
        if known is not None:
            prefix = f"{known[0]}/"
            for node, (path, _) in list(self._dirs.items()):
                if path.startswith(prefix):
                    del self._dirs[node]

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

    def _open(self) -> bool:
        return self._config().archive_mode == "move"

    async def _refuse(self, ok: bool, what: str, path: str | None, file_id: str, name: str | None = None) -> None:
        if ok:
            return
        if path is None:  # 定不出在哪: 多半文件已经不在原处, 不等于在归档外
            if name is None:
                row = await self._repo.cloud115_file(file_id)
                name = row.name if row is not None else file_id
            raise Rejected(f"115 上找不到它, 请重新盘点 (没有{what} {name})")
        raise OutsideArchive(f"想动归档外的东西: 没有{what} {path}")

    # --- 读 ---

    async def account(self) -> Account:
        return await self._inner.account()

    async def list_page(self, dir_id: str, offset: int, limit: int) -> Page:
        page = await self._inner.list_page(dir_id, offset, limit)
        if page.trail is not None:
            self._chain(page.trail)
        if offset == 0:  # 重新列一遍: 上次列到、这次没了的不再算在这里
            for node, record in list(self._items.items()):
                if record[0] == dir_id:
                    del self._items[node]
        now = self._clock()
        for entry in page.entries:
            self._items[entry.id] = (dir_id, entry.name, now)
        return page

    async def recycled(self, offset: int, limit: int) -> list[RecycledEntry]:
        return await self._inner.recycled(offset, limit)

    async def close(self) -> None:
        await self._inner.close()

    # --- 写 ---

    async def mkdir(self, parent_id: str, name: str) -> str:
        path = None
        if not self._open():
            parent = await self._dir(parent_id)
            path = child_path(parent, name) if parent is not None else None
            await self._refuse(self._makes(path), "新建文件夹", path, name, name)
        made = await self._inner.mkdir(parent_id, name)
        now = self._clock()
        self._items[made] = (parent_id, name, now)
        if path is not None:
            self._dirs[made] = (path, now)
        return made

    async def move(self, file_id: str, to_dir_id: str) -> None:
        if not self._open():
            source, target = await self._path(file_id), await self._dir(to_dir_id)
            await self._refuse(self._inside(source, file_id), "移动", source, file_id)
            await self._refuse(self._receives(target), "移动到", target, to_dir_id)
        known = self._items.get(file_id)
        try:
            await self._inner.move(file_id, to_dir_id)
        finally:  # 没应答时可能已经挪了: 记录作废, 下次现查
            self._forget_below(file_id)
            self._items.pop(file_id, None)
        if known is not None:
            self._items[file_id] = (to_dir_id, known[1], self._clock())

    async def copy(self, file_id: str, to_dir_id: str) -> None:
        if not self._open():
            target = await self._dir(to_dir_id)
            await self._refuse(self._receives(target), "复制到", target, to_dir_id)
        await self._inner.copy(file_id, to_dir_id)

    async def rename(self, file_id: str, name: str) -> None:
        if not self._open():
            path = await self._path(file_id)
            await self._refuse(self._inside(path, file_id), "改名", path, file_id)
        known = self._items.get(file_id)
        try:
            await self._inner.rename(file_id, name)
        finally:
            self._forget_below(file_id)
            self._items.pop(file_id, None)
        if known is not None:
            self._items[file_id] = (known[0], name, self._clock())

    async def delete(self, file_id: str) -> None:
        if not self._open():
            path = await self._path(file_id)
            await self._refuse(self._inside(path, file_id), "删除", path, file_id)
        try:
            await self._inner.delete(file_id)
        finally:
            self._forget_below(file_id)
            self._items.pop(file_id, None)

    async def restore(self, recycle_id: str) -> None:
        if not self._open():
            allowed = _ALLOWED.get()
            if allowed is None or not allowed.restore:
                raise OutsideArchive(f"想动归档外的东西: 没有还原回收站里的 {recycle_id}")
        await self._inner.restore(recycle_id)
