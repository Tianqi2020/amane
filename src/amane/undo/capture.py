"""(fork) 取前像与后像."""

from collections.abc import AsyncGenerator, Iterable, Mapping
from contextlib import asynccontextmanager
from typing import Any

from sqlmodel.ext.asyncio.session import AsyncSession

from ..db.undo_models import UndoRecord
from .rows import find_row, pk_of, references, referencing, select_rows
from .store import REDACTED, is_secret_column, new_name, undo_dir, write_archive

__all__ = ["Recorder", "recording", "referencing"]

SWEPT_PARENTS = frozenset({"actors", "directors", "tags"})
"""删掉影片后可能被空条目清理顺手删掉的目标表: 连带记一份, 放回时缺了能一起补回."""

type _Key = tuple[str, tuple[Any, ...]]


def _key(table: str, row: Mapping[str, Any]) -> _Key:
    return table, tuple(row[c] for c in pk_of(table))


def _clean(row: Mapping[str, Any]) -> dict[str, Any]:
    return {c: (REDACTED if v not in (None, "") and is_secret_column(c) else v) for c, v in row.items()}


class Recorder:
    def __init__(self, session: AsyncSession, record: UndoRecord, payload: dict[str, Any] | None) -> None:
        self._session = session
        self.record = record
        self.payload: dict[str, Any] = dict(payload or {})
        self._dir = undo_dir(session)
        self._name = new_name()
        self._before: dict[_Key, dict[str, Any]] = {}
        self._roots: dict[_Key, None] = {}
        self._parents: dict[tuple[str, Any], dict[str, Any]] = {}
        self.entries: list[dict[str, Any]] = []
        self.committed = False

    async def capture(self, table: str, values: Iterable[Any], column: str = "id") -> int:
        """``table`` 里 ``column`` 在 ``values`` 中的行, 连同引用它们的子表行 (逐层) 取前像并写进留档. 返回直接命中的行数."""
        await self._session.flush()
        found = await select_rows(self._session, table, column, values)
        for row in found:
            self._roots[_key(table, row)] = None
        for key, row in (await self._walk(table, found)).items():
            if key not in self._before:
                self._before[key] = row
                await self._note_parents(key[0], row)
        self._write([{"t": k[0], "before": _clean(r), "root": k in self._roots} for k, r in self._before.items()])
        return len(found)

    def add(self, entry: dict[str, Any]) -> None:
        """直接给一条改动 (放回时用): ``{"t", "before", "after", "root"}``."""
        self.entries.append({**entry, "before": entry.get("before") and _clean(entry["before"])})

    async def _walk(self, table: str, rows: list[dict[str, Any]]) -> dict[_Key, dict[str, Any]]:
        seen: dict[_Key, dict[str, Any]] = {}
        queue = [(table, rows)]
        while queue:
            name, batch = queue.pop(0)
            fresh = [r for r in batch if _key(name, r) not in seen]
            for row in fresh:
                seen[_key(name, row)] = row
            ids = [r["id"] for r in fresh if "id" in r]
            if not ids:
                continue
            for child, column in referencing(name):
                if found := await select_rows(self._session, child, column, ids):
                    queue.append((child, found))
        return seen

    async def _note_parents(self, table: str, row: Mapping[str, Any]) -> None:
        for column, target in references(table):
            value = row.get(column)
            if target not in SWEPT_PARENTS or value is None or (target, value) in self._parents:
                continue
            parent = await find_row(self._session, target, {"id": value})
            if parent is None:
                continue
            children: list[dict[str, Any]] = []
            for child, child_column in referencing(target):
                if len(references(child)) != 1:  # 两头都指向别表的是关联表, 不属于这个条目本身
                    continue
                rows = await select_rows(self._session, child, child_column, [value])
                children += [{"t": child, "column": child_column, "row": _clean(found)} for found in rows]
            self._parents[(target, value)] = {"t": target, "row": _clean(parent), "children": children}

    def _write(self, entries: list[dict[str, Any]]) -> None:
        body = {"version": 1, "entries": entries, "parents": list(self._parents.values()), "payload": self.payload}
        self.record.bytes = write_archive(self._dir, self._name, body)
        self.record.file = self._name

    async def finish(self) -> None:
        """改完取后像: 没变的行不留; 多出来的子表行记为新增."""
        await self._session.flush()
        for key, before in self._before.items():
            table, values = key
            after = await find_row(self._session, table, dict(zip(pk_of(table), values, strict=True)))
            if after != before:
                self.entries.append(
                    {"t": table, "before": _clean(before), "after": after and _clean(after), "root": key in self._roots}
                )
        for table, values in self._roots:
            row = await find_row(self._session, table, dict(zip(pk_of(table), values, strict=True)))
            if row is None:
                continue
            for key, found in (await self._walk(table, [row])).items():
                if key not in self._before and not any(_entry_key(e) == key for e in self.entries):
                    self.entries.append({"t": key[0], "before": None, "after": _clean(found), "root": False})

    async def commit(self) -> UndoRecord | None:
        """取后像、写记录、提交事务. 什么都没变时只提交, 不留记录."""
        await self.finish()
        if not self.entries and not self.payload:
            self.discard()
            await self._session.commit()
            self.committed = True
            return None
        gone = {
            (target, e["before"].get(column))
            for e in self.entries
            if e["after"] is None
            for column, target in references(e["t"])
        }
        self._parents = {k: v for k, v in self._parents.items() if k in gone}
        self._write(self.entries)
        self._session.add(self.record)
        await self._session.commit()
        self.committed = True
        return self.record

    def discard(self) -> None:
        if self.record.file:
            (self._dir / self.record.file).unlink(missing_ok=True)
            self.record.file = ""


def _entry_key(entry: Mapping[str, Any]) -> _Key:
    return _key(entry["t"], entry["before"] or entry["after"])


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
    )
    recorder = Recorder(session, record, payload)
    try:
        yield recorder
    finally:
        if not recorder.committed:
            recorder.discard()
