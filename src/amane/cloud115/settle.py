"""核实「将做」的一步 (``Cloud115OpStatus.PENDING``): 接口调了、结果没来得及记下 (进程被杀、应答丢了).

只看网盘现状, 只读. 按文件 id 认; 拿不到肯定的证据就不下结论, 由调用方原样留着并告诉用户.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING

from ..db.cloud115_models import Cloud115OpKind
from .api import ROOT_ID, Rejected
from .scan import list_all

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable, Sequence

    from ..db.cloud115_models import Cloud115Op
    from .api import Cloud115Api, Entry, RecycledEntry

_RECYCLE_PAGE = 100
_RECYCLE_PAGES = 20
"""最多翻回收站的前这么多页找被删的文件 (最近删的在前)."""
_SLACK = timedelta(minutes=5)
"""115 的时刻与本机时钟的容差."""
_COPY_NUMBER = re.compile(r"\(\d{1,3}\)(?=\.[^.]*$|$)")
"""115 给同名的新副本加的编号."""
_COPY_SHOWS_WITHIN = timedelta(minutes=1)
"""复制发出后这么久目标里仍没有, 才算没做成 (115 的副本不一定马上列得到)."""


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

    async def recycled(self, op: Cloud115Op, *, copy: bool = False) -> RecycledEntry | None:
        """回收站里 ``op`` 删掉的那一项. 115 不给原文件 id: 名字、大小、删前所在文件夹都对上, 删除时刻不早于这条记录.

        ``copy``: 找撤销时删掉的副本. 它在复制到的文件夹里删的, 叫复制前后的名字 (含 115 改过写法的).
        """
        if self._recycled is None:
            items: list[RecycledEntry] = []
            for page in range(_RECYCLE_PAGES):
                found = await self._api.recycled(page * _RECYCLE_PAGE, _RECYCLE_PAGE)
                items.extend(found)
                if len(found) < _RECYCLE_PAGE:
                    break
            self._recycled = items
        by_id = next((item for item in self._recycled if item.file_id == op.file_id), None)
        if by_id is not None:
            return by_id
        since = as_utc(op.created_at)
        parent = op.parent_after if copy else op.parent_before
        wanted = {name.casefold() for name in (op.name_before, op.name_after) if name}

        def named(name: str) -> bool:
            if not copy:
                return name == op.name_before
            return name.casefold() in wanted or _COPY_NUMBER.sub("", name).casefold() in wanted

        matches = [
            (item.deleted_at - since, item)
            for item in self._recycled
            if item.file_id is None
            and named(item.name)
            and item.size == op.size
            and item.parent_id is not None
            and item.parent_id == parent
            and item.deleted_at is not None
            and item.deleted_at >= since - _SLACK
        ]
        return min(matches, key=lambda match: abs(match[0]))[1] if matches else None

    def forget_recycled(self, item: RecycledEntry) -> None:
        if self._recycled is not None:
            self._recycled.remove(item)


def as_utc(moment: datetime) -> datetime:
    """库里读出来的时刻不带时区, 记的是 UTC."""
    return moment if moment.tzinfo is not None else moment.replace(tzinfo=UTC)


def _same_name(listings: Sequence[dict[str, Entry] | None], name: str | None) -> bool:
    return name is not None and any(e.name == name for entries in listings if entries for e in entries.values())


async def _copied(drive: Drive, op: Cloud115Op, indexed: Callable[[str], Awaitable[bool]]) -> Verdict:
    target = await drive.entries(op.parent_after)
    if target is None:
        return Verdict(None, "目标文件夹列不出")
    wanted = {name.casefold() for name in (op.name_before, op.name_after) if name}
    since = as_utc(op.created_at) - _SLACK
    # 比这条记录早的不是这次复制出来的 (多半是用户自己的 ``名字(1)``). 有时刻的按时刻认 (盘点可能已经把副本记进索引);
    # 没有时刻的才看索引里有没有.
    matching = [
        e
        for e in target.values()
        if not e.is_dir
        and e.size == op.size
        and (not op.sha1 or e.sha1 == op.sha1)
        and _COPY_NUMBER.sub("", e.name).casefold() in wanted
    ]
    found = [e for e in matching if e.created_at is not None and as_utc(e.created_at) >= since]
    untimed = [e for e in matching if e.created_at is None]
    found += [e for e in untimed if not await indexed(e.id)]
    if not found and untimed:
        return Verdict(None, "目标文件夹里有一样的, 认不出是不是这次复制的")
    found = [e for e in found if e.name.casefold() in wanted] or found
    if len(found) > 1:
        return Verdict(None, "目标文件夹里有几个一样的, 认不出哪个是这次复制的")
    return Verdict(True, new_id=found[0].id) if found else Verdict(False)


async def settle(
    drive: Drive,
    op: Cloud115Op,
    indexed: Callable[[str], Awaitable[bool]],
    *,
    sleep: Callable[[float], Awaitable[None]],
    now: Callable[[], datetime],
) -> Verdict:
    if op.kind == Cloud115OpKind.DELETE:
        source = await drive.entries(op.parent_before)
        if source is not None and op.file_id in source:
            return Verdict(False)
        if await drive.recycled(op) is not None:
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
        if await drive.recycled(op) is not None:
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
        verdict = await _copied(drive, op, indexed)
        wait = min(_COPY_SHOWS_WITHIN - (now() - as_utc(op.created_at)), _COPY_SHOWS_WITHIN)
        if verdict.done is False and wait > timedelta(0):  # 刚发出就重启的: 等满时间再看一次, 免得多复制一份
            await sleep(wait.total_seconds())
            verdict = await _copied(drive, op, indexed)
        return verdict
    if op.kind == Cloud115OpKind.MKDIR:
        parent = await drive.entries(op.parent_after or ROOT_ID)
        if parent is None:
            return Verdict(None, "上级文件夹列不出")
        made = next((e for e in parent.values() if e.is_dir and e.name == op.name_after), None)
        return Verdict(False) if made is None else Verdict(True, new_id=made.id)
    return Verdict(None, f"不认识的操作 {op.kind}")
