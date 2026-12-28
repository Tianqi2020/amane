"""(fork) 取前像与后像."""

import asyncio
import uuid
from collections.abc import AsyncGenerator, Callable, Iterable, Mapping
from contextlib import asynccontextmanager, suppress
from typing import Any

import structlog
from sqlalchemy import event
from sqlalchemy.orm import Session
from sqlmodel.ext.asyncio.session import AsyncSession

from ..db.undo_models import UndoRecord
from .rows import SLIM_COLUMNS, find_rows, pk_of, references, referencing, select_rows
from .store import clean_value, new_name, undo_dir, write_archive

__all__ = ["BATCH_SIZE", "Recorder", "new_batch", "recording", "referencing"]

logger = structlog.get_logger()

BATCH_SIZE = 200
"""批量操作每这么多个对象一条记录、一个写事务, 同一个批次号, 可整批放回."""

SWEPT_PARENTS = frozenset({"actors", "directors", "tags", "task_groups"})
"""删掉影片后可能被空条目清理顺手删掉的目标表: 连带记一份, 放回时缺了能一起补回."""

IDENTIFIED = {"metadata": "created_at", "actors": "created_at", "libraries": "path", "media_files": "created_at"}
"""指向这些表的行, 留档里带上所指那一条的入库时间 (媒体库表没有入库时间, 带路径)."""

type _Key = tuple[str, tuple[Any, ...]]


def _key(table: str, row: Mapping[str, Any]) -> _Key:
    return table, tuple(row[c] for c in pk_of(table))


def _clean(table: str, row: Mapping[str, Any]) -> dict[str, Any]:
    return {c: clean_value(table, c, v) for c, v in row.items()}


class Recorder:
    def __init__(self, session: AsyncSession, record: UndoRecord, payload: dict[str, Any] | None) -> None:
        self._session = session
        self.record = record
        self.payload: dict[str, Any] = dict(payload or {})
        self._dir = undo_dir(session)
        self._name = new_name()
        self._before: dict[_Key, dict[str, Any]] = {}
        self._roots: dict[_Key, None] = {}
        self._scans: list[tuple[str, str, tuple[Any, ...], tuple[str, ...] | None]] = []
        self._parents: dict[tuple[str, Any], dict[str, Any]] = {}
        self._idents: dict[tuple[str, Any], Any] = {}
        self.entries: list[dict[str, Any]] = []
        self.committed = False
        self.side_path = self._dir / f"{self._name}.db"
        """这条记录另带的大文件 (译文库备份) 放这里; 记录丢弃、清理时一起删."""

    async def capture(self, table: str, values: Iterable[Any], column: str = "id") -> int:
        """``table`` 里 ``column`` 在 ``values`` 中的行, 连同引用它们的子表行 (逐层) 取前像并写进留档. 返回直接命中的行数."""
        await self._session.flush()
        found = await select_rows(self._session, table, column, values)
        for row in found:
            self._roots[_key(table, row)] = None
        fresh: dict[str, list[dict[str, Any]]] = {}
        for key, row in (await self._walk(table, found)).items():
            if key not in self._before:
                self._before[key] = row
                fresh.setdefault(key[0], []).append(row)
        for name, batch in fresh.items():
            await self._note_parents(name, batch)
        await self._write_before()
        return len(found)

    async def capture_deleted(self, table: str, row_ids: list[int]) -> None:
        """马上要删的几行连同引用它的子表行记成删除. 只记在内存里, 提交时随整份留档写一次:
        逐行重写留档是平方级的, 而且写进去的半成品在回滚后撤不回."""
        await self._session.flush()
        found = await select_rows(self._session, table, "id", row_ids)
        wanted = set(row_ids)
        fresh: dict[str, list[dict[str, Any]]] = {}
        for key, row in (await self._walk(table, found)).items():
            fresh.setdefault(key[0], []).append(row)
            root = key[0] == table and row.get("id") in wanted
            self.entries.append({"t": key[0], "before": _clean(key[0], row), "after": None, "root": root})
        for name, batch in fresh.items():
            await self._note_parents(name, batch)

    async def capture_rows(self, table: str, column: str, values: Iterable[Any], *, full: bool = False) -> None:
        """只取 ``table`` 里 ``column`` 在 ``values`` 中的这些行 (不带子表): 给「改了但不删」的行用.

        改完之后按同样的条件再查一遍, 多出来的行记为新增.
        """
        await self._session.flush()
        wanted = tuple(values)
        columns = None if full else SLIM_COLUMNS.get(table)
        self._scans.append((table, column, wanted, columns))
        fresh: list[dict[str, Any]] = []
        for row in await select_rows(self._session, table, column, wanted, columns):
            key = _key(table, row)
            if key not in self._before:
                self._before[key] = row
                fresh.append(row)
        await self._note_parents(table, fresh)
        await self._write_before()

    async def _write_before(self) -> None:
        await self._write(  # 已经记下的改动一起留着: 分批放回时这次重写不能把前几批丢了
            self.entries
            + [{"t": k[0], "before": _clean(k[0], r), "root": k in self._roots} for k, r in self._before.items()]
        )

    def add(self, entry: dict[str, Any]) -> None:
        """直接给一条改动 (放回时用): ``{"t", "before", "after", "root"}``."""
        before = entry.get("before")
        self.entries.append({**entry, "before": before and _clean(entry["t"], before)})

    async def _walk(self, table: str, rows: list[dict[str, Any]]) -> dict[_Key, dict[str, Any]]:
        seen: dict[_Key, dict[str, Any]] = {}
        queue = [(table, rows)]
        while queue:
            name, batch = queue.pop(0)
            fresh: list[dict[str, Any]] = []
            for row in batch:
                if (key := _key(name, row)) not in seen:
                    seen[key] = row
                    fresh.append(row)
            ids = [r["id"] for r in fresh if "id" in r]
            if not ids:
                continue
            for child, column in referencing(name):
                if found := await select_rows(self._session, child, column, ids):
                    if child == name:
                        for row in found:
                            seen.setdefault(_key(name, row), row)
                    else:
                        queue.append((child, found))
        return seen

    async def _note_parents(self, table: str, rows: list[dict[str, Any]]) -> None:
        for column, target in references(table):
            if target in IDENTIFIED:  # 编号会被复用: 记下所指那一条的入库时间, 放回时核对
                wanted = [
                    r[column] for r in rows if r.get(column) is not None and (target, r[column]) not in self._idents
                ]
                for found in await select_rows(self._session, target, "id", wanted):
                    self._idents[(target, found["id"])] = found.get(IDENTIFIED[target])
            if target not in SWEPT_PARENTS:
                continue
            values = [r[column] for r in rows if r.get(column) is not None and (target, r[column]) not in self._parents]
            if not values:
                continue
            parents = await select_rows(self._session, target, "id", values)
            children: dict[Any, list[dict[str, Any]]] = {}
            ids = [parent["id"] for parent in parents]
            for child, child_column in () if target == "task_groups" else referencing(target):  # 组里的任务不跟着补
                if len(references(child)) != 1:  # 两头都指向别表的是关联表, 不属于这个条目本身
                    continue
                for found in await select_rows(self._session, child, child_column, ids):
                    children.setdefault(found[child_column], []).append(
                        {"t": child, "column": child_column, "row": _clean(child, found)}
                    )
            for parent in parents:
                self._parents[(target, parent["id"])] = {
                    "t": target,
                    "row": _clean(target, parent),
                    "children": children.get(parent["id"], []),
                }

    async def _write(self, entries: list[dict[str, Any]]) -> None:
        body = {
            "version": 1,
            "entries": entries,
            "parents": list(self._parents.values()),
            "idents": [[*k, v] for k, v in self._idents.items()],
            "payload": self.payload,
        }
        # 压缩和落盘放线程里: 一批几百部时不卡事件循环
        self.record.bytes = await asyncio.to_thread(write_archive, self._dir, self._name, body)
        self.record.file = self._name

    async def finish(self) -> None:
        """改完取后像: 没变的行不留; 多出来的子表行记为新增."""
        await self._session.flush()
        groups: dict[tuple[str, tuple[str, ...]], list[tuple[Any, ...]]] = {}
        for (table, values), row in self._before.items():
            groups.setdefault((table, tuple(row)), []).append(values)
        now: dict[str, dict[tuple[Any, ...], dict[str, Any]]] = {}
        for (table, columns), keys in groups.items():  # 后像只取前像有的那几列
            now.setdefault(table, {}).update(await find_rows(self._session, table, keys, columns))
        for key, before in self._before.items():
            table, values = key
            after = now[table].get(values)
            if after != before:
                self.entries.append(
                    {
                        "t": table,
                        "before": _clean(table, before),
                        "after": after and _clean(table, after),
                        "root": key in self._roots,
                    }
                )
        roots: dict[str, list[dict[str, Any]]] = {}
        for table, values in self._roots:
            if row := now[table].get(values):
                roots.setdefault(table, []).append(row)
        known = {_entry_key(e) for e in self.entries}
        for table, rows in roots.items():
            for key, found in (await self._walk(table, rows)).items():
                if key not in self._before and key not in known:
                    known.add(key)
                    self.entries.append({"t": key[0], "before": None, "after": _clean(key[0], found), "root": False})
        for table, column, values, columns in self._scans:
            for row in await select_rows(self._session, table, column, values, columns):
                key = _key(table, row)
                if key not in self._before and key not in known:
                    known.add(key)
                    self.entries.append({"t": table, "before": None, "after": _clean(table, row), "root": False})
        self._before.clear()  # 已经进了 ``entries``: 分批提交时下一批不重复算
        self._roots.clear()
        self._scans.clear()

    async def stage(self) -> UndoRecord | None:
        """取后像、写留档、把记录加进事务 (不提交). 什么都没变返回 None."""
        await self.finish()
        if not self.entries and not self.payload:
            self.discard()
            return None
        gone = {
            (target, e["before"].get(column))
            for e in self.entries
            if e["after"] is None
            for column, target in references(e["t"])
        }
        deleted = {(e["t"], e["before"].get("id")) for e in self.entries if e["after"] is None}  # 本身就在记录里的
        self._parents = {k: v for k, v in self._parents.items() if k in gone and k not in deleted}
        await self._write(self.entries)
        if self.side_path.is_file():
            self.record.bytes += self.side_path.stat().st_size
        self._session.add(self.record)
        return self.record

    async def commit(self) -> UndoRecord | None:
        """``stage`` 之后提交事务."""
        record = await self.stage()
        self.committed = True  # 可能已提交: 取消会在提交做完后才抛出来, 从这里起出什么错都不删留档
        await self._session.commit()
        return record

    def discard(self) -> None:
        with suppress(OSError):  # 清理不掉不能盖过原来的错误
            self.side_path.unlink(missing_ok=True)
        if self.record.file:
            with suppress(OSError):
                (self._dir / self.record.file).unlink(missing_ok=True)
            self.record.file = ""


def _entry_key(entry: Mapping[str, Any]) -> _Key:
    return _key(entry["t"], entry["before"] or entry["after"])


def new_batch() -> str:
    return uuid.uuid4().hex


class Staged:
    """同一个事务里的几条记录: 各自 ``stage``, 最后一起提交; 没提交成全部丢掉留档."""

    def __init__(self, session: AsyncSession) -> None:
        self._session = session
        self._recorders: list[Recorder] = []
        self._on_commit: list[Callable[[], None]] = []

    def on_commit(self, callback: Callable[[], None]) -> None:
        """事务提交成功后调一次; 回滚则不调."""
        self._on_commit.append(callback)

    def committed_by_session(self) -> None:
        """``staged`` 挂在会话上: 不管事务由谁提交, 提交后这些记录的留档都保住."""
        self.keep()
        callbacks, self._on_commit = self._on_commit, []
        for callback in callbacks:
            try:
                callback()
            except Exception:  # 事务已经提交: 回调出错不能让写入报失败
                logger.warning("after-commit callback failed", exc_info=True)

    def mark(self) -> int:
        """配 ``discard_since``: 保存点前记下位置."""
        return len(self._recorders)

    def discard_since(self, mark: int) -> None:
        """保存点回滚后: 丢掉 ``mark`` 之后建的记录和留档."""
        for recorder in self._recorders[mark:]:
            recorder.discard()
        del self._recorders[mark:]

    def new(self, **record: Any) -> Recorder:
        recorder = Recorder(self._session, UndoRecord(**record), None)
        self._recorders.append(recorder)
        return recorder

    def keep(self) -> None:
        """之后不再丢留档. 提交中途被取消时提交可能已经做完, 所以要在提交前调用."""
        for recorder in self._recorders:
            recorder.committed = True  # 同 ``Recorder.commit``; 真没提交成的留档由启动核对清掉

    async def commit(self) -> None:
        self.keep()
        await self._session.commit()

    def discard(self) -> None:
        for recorder in self._recorders:
            if not recorder.committed:
                recorder.discard()


@asynccontextmanager
async def staged(session: AsyncSession) -> AsyncGenerator[Staged]:
    group = Staged(session)
    target = session.sync_session

    def committed(current: Session) -> None:
        if not current.in_nested_transaction():  # 释放保存点也派发这个事件, 那时还没提交
            group.committed_by_session()

    event.listen(target, "after_commit", committed)
    try:
        yield group
    finally:
        event.remove(target, "after_commit", committed)
        group.discard()


@asynccontextmanager
async def recording(
    session: AsyncSession,
    *,
    kind: str,
    title: str,
    action: str,
    entity: str = "",
    entity_id: int | None = None,
    origin: str = "user",
    payload: dict[str, Any] | None = None,
    blocked_reason: str | None = None,
    batch: str | None = None,
) -> AsyncGenerator[Recorder]:
    """一条撤销记录的范围 (用法见包文档). ``payload`` 是改库之外要留的东西 (交给 ``HANDLERS[kind]`` 放回)."""
    record = UndoRecord(
        kind=kind,
        title=title,
        action=action,
        entity=entity,
        entity_id=entity_id,
        origin=origin,
        blocked_reason=blocked_reason,
        batch=batch,
    )
    recorder = Recorder(session, record, payload)
    try:
        yield recorder
    finally:
        if not recorder.committed:
            recorder.discard()
