"""核实「将做」的一步 (``Cloud115OpStatus.PENDING``): 接口调了、结果没来得及记下 (进程被杀、应答丢了).

只看网盘现状, 只读. 按文件 id 认; 拿不到肯定的证据就不下结论, 由调用方原样留着并告诉用户.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import TYPE_CHECKING

from ..db.cloud115_models import Cloud115OpKind
from .api import ROOT_ID, Rejected
from .scan import list_all

if TYPE_CHECKING:
    from collections.abc import Sequence

    from ..db.cloud115_models import Cloud115Op
    from .api import Cloud115Api, Entry, RecycledEntry

_RECYCLE_PAGE = 100
_RECYCLE_PAGES = 20
"""最多翻回收站的前这么多页找被删的文件 (最近删的在前)."""
_COPY_NUMBER = re.compile(r"\(\d{1,3}\)(?=\.[^.]*$|$)")
"""115 给同名的新副本加的编号."""


@dataclass(frozen=True, slots=True)
class Verdict:
    done: bool | None
    """做成了 / 没做成 / 核实不了 (``None``)."""
    note: str = ""
    """核实不了时: 现在在哪、为什么说不准."""
    new_id: str | None = None
    """新建文件夹做成时, 它的 id."""


class Drive:
    """核实与撤销用到的只读查询. 回收站只翻一次."""

    def __init__(self, api: Cloud115Api, page_size: int) -> None:
        self._api = api
        self._page_size = page_size
        self._recycled: list[RecycledEntry] | None = None

    async def entries(self, dir_id: str | None) -> dict[str, Entry] | None:
        """现列一个目录; 目录列不出 (不在了等) 返回 ``None``. 接口不通、登录失效等照常抛出."""
        if dir_id is None:
            return None
        try:
            return {entry.id: entry for entry in await list_all(self._api, dir_id, self._page_size)}
        except Rejected:
            return None

    async def recycled(self, file_id: str, name: str | None, size: int) -> RecycledEntry | None:
        if self._recycled is None:
            items: list[RecycledEntry] = []
            for page in range(_RECYCLE_PAGES):
                found = await self._api.recycled(page * _RECYCLE_PAGE, _RECYCLE_PAGE)
                items.extend(found)
                if len(found) < _RECYCLE_PAGE:
                    break
            self._recycled = items
        by_id = next((item for item in self._recycled if item.file_id == file_id), None)
        if by_id is not None:
            return by_id
        return next(
            (i for i in self._recycled if i.file_id is None and i.name == name and i.size == size),
            None,
        )

    def forget_recycled(self, item: RecycledEntry) -> None:
        if self._recycled is not None:
            self._recycled.remove(item)


def _same_name(listings: Sequence[dict[str, Entry] | None], name: str | None) -> bool:
    return name is not None and any(e.name == name for entries in listings if entries for e in entries.values())


async def settle(drive: Drive, op: Cloud115Op) -> Verdict:
    if op.kind == Cloud115OpKind.DELETE:
        source = await drive.entries(op.parent_before)
        if source is not None and op.file_id in source:
            return Verdict(False)
        if await drive.recycled(op.file_id, op.name_before, op.size) is not None:
            return Verdict(True)
        return Verdict(None, "原处和回收站都查不到")
    if op.kind == Cloud115OpKind.MOVE:
        source = await drive.entries(op.parent_before)
        target = await drive.entries(op.parent_after)
        at_source = source is not None and op.file_id in source
        at_target = target is not None and op.file_id in target
        if at_source != at_target:
            return Verdict(at_target)
        if at_source:
            return Verdict(None, "原处和新处都列到了它")
        if await drive.recycled(op.file_id, op.name_before, op.size) is not None:
            return Verdict(None, "现在在 115 回收站里")
        why = "原处和新处都查不到" if source is not None and target is not None else "文件夹列不出, 查不到"
        if _same_name((source, target), op.name_after):
            why += " (那里同名的是别的文件)"
        return Verdict(None, why)
    if op.kind == Cloud115OpKind.RENAME:
        source = await drive.entries(op.parent_before)
        entry = source.get(op.file_id) if source is not None else None
        if entry is None:
            return Verdict(None, "原文件夹里查不到")
        if entry.name in (op.name_before, op.name_after):
            return Verdict(entry.name == op.name_after)
        return Verdict(None, f"现在叫 {entry.name}")
    if op.kind == Cloud115OpKind.COPY:
        target = await drive.entries(op.parent_after)
        if target is None:
            return Verdict(None, "目标文件夹列不出")
        wanted = {name.casefold() for name in (op.name_before, op.name_after) if name}
        made = next(
            (
                e
                for e in target.values()
                if not e.is_dir
                and e.size == op.size
                and (not op.sha1 or e.sha1 == op.sha1)
                and _COPY_NUMBER.sub("", e.name).casefold() in wanted
            ),
            None,
        )
        return Verdict(False) if made is None else Verdict(True, new_id=made.id)
    if op.kind == Cloud115OpKind.MKDIR:
        parent = await drive.entries(op.parent_after or ROOT_ID)
        if parent is None:
            return Verdict(None, "上级文件夹列不出")
        made = next((e for e in parent.values() if e.is_dir and e.name == op.name_after), None)
        return Verdict(False) if made is None else Verdict(True, new_id=made.id)
    return Verdict(None, f"不认识的操作 {op.kind}")
