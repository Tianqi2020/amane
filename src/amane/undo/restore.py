"""(fork) 按一条撤销记录放回. 放回本身也记一条, 可以再撤回去.

- 删掉的行写回: 原编号空着就用原编号, 被占就换新号, 指向它的列跟着改; 连带行的 ``id`` 一律换新.
- 改过的行: 现在的值还等于改后的值才改回; 之后又被改过的列跳过并逐列列出.
- 新增的行删掉 (之后又改过的不删).
"""

import asyncio
import json
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import DateTime
from sqlmodel import SQLModel
from sqlmodel.ext.asyncio.session import AsyncSession

from ..db.undo_models import UndoRecord
from .capture import Recorder, recording
from .finish import finish_restore
from .rows import (
    delete_row,
    find_row,
    find_rows,
    has_rowid_id,
    insert_row,
    pk_of,
    references,
    table_of,
    unique_keys,
    update_row,
)
from .store import MASKED, is_hidden, read_archive, undo_dir

_BOOKKEEPING = frozenset({"updated_at"})
_ADOPT = {"libraries": "path", "media_files": "path"}
"""写回前按这一列找现成的行: 删库后按原路径重建、文件重新扫描过, 绑定要对到现在的行上."""
_FILE_FACTS = frozenset({"id", "path", "path_key", "library_id", "oshash", "size", "created_at", "updated_at"})
"""认领现成的文件行时不动的列: 身份与磁盘上量出来的."""
_GONE = object()
_NAMED_COLUMNS = {"actors": "actor", "studio": "studio", "publisher": "publisher", "series": "series"}
"""NFO 里写着名字文本的影片列."""
_USER_OWNED = frozenset({"comments", "metadata_user_tags", "media_files"})
"""同番号已重新入库时, 只把这些 (和个人评分) 接到现在的片上; 名单、审核等按现在的."""
_KEYED = frozenset({"locked_fields", "field_sources", "external_ids"})
"""按项记账的列表 / 字典列: 只改回这条记录动过的项, 别的项保留现在的值."""


@dataclass(slots=True)
class RestoreResult:
    already: bool = False
    restored: int = 0
    missing: list[dict[str, Any]] = field(default_factory=list)
    """没放回的行: ``{"table", "id", "reason"}``."""
    skipped: list[dict[str, Any]] = field(default_factory=list)
    """没改回的列: ``{"table", "id", "column", "reason"}``."""
    notes: list[str] = field(default_factory=list)
    renames: list[tuple[str, str, str]] = field(default_factory=list)
    """影片名单里改回的名字 ``(分类, 现名, 改回的名)`` 与这些影片: 调用方照界面改名那样同步 NFO (不进应答)."""
    films: list[int] = field(default_factory=list)
    libraries_restored: list[int] = field(default_factory=list)
    """写回的媒体库: 调用方让监视器重新接上."""
    record_id: int | None = None
    """这次放回自己的记录号 (用它可以再撤回去)."""
    inserted: list[tuple[str, dict[str, Any], bool]] = field(default_factory=list)
    """写回的行 ``(表, 行, 是否根行)``, 供调用方做收尾 (不进应答)."""


type Handler = Callable[[AsyncSession, UndoRecord, dict[str, Any], RestoreResult], Awaitable[None]]

HANDLERS: dict[str, Handler] = {}
"""库外内容 (``payload``) 的放回办法, 按记录 ``kind`` 登记."""


class RestoreBlocked(Exception):
    """这条记录不能在程序里恢复."""


def _ordered(entries: list[dict[str, Any]]) -> list[dict[str, Any]]:
    rank = {t.name: i for i, t in enumerate(SQLModel.metadata.sorted_tables)}  # 没有的表排最后
    return sorted(entries, key=lambda e: rank.get(e["t"], len(rank)))


def _ident(table: str, row: Mapping[str, Any]) -> Any:
    values = [row.get(c) for c in pk_of(table)]
    return values[0] if len(values) == 1 else values


def _same(a: Any, b: Any) -> bool:
    if a == b:
        return True
    if isinstance(a, str) and isinstance(b, str) and a[:1] in "[{":
        try:
            return json.loads(a) == json.loads(b)
        except ValueError:
            return False
    return False


class _Restorer:
    def __init__(self, session: AsyncSession, recorder: Recorder, result: RestoreResult) -> None:
        self.session = session
        self.recorder = recorder
        self.result = result
        self.ids: dict[tuple[str, Any], Any] = {}
        self.idents: dict[tuple[str, Any], Any] = {}
        self.renamed: dict[str, dict[str, str]] = {}
        """条目表 -> {记录里的名字: 现在的名字}: 写回影片时名单按现名写."""
        self.current: dict[tuple[str, Any], dict[str, Any]] = {}
        """改过的行现在的样子, 按表一批取好 (只取要比的列), 用一次丢一次."""
        self.adopted_films: set[Any] = set()
        self.done: dict[str, Any] = {}
        """写回过的行 -> 它现在的编号: 只放回一部分的记录再点时不重复写."""

    def remap(self, table: str, row: Mapping[str, Any]) -> tuple[dict[str, Any], str | None]:
        """把指向别表的列换成现在的编号; 第二项是指向的对象没放回来的列."""
        out = dict(row)
        for column, target in references(table):
            value = out.get(column)
            if value is None:
                continue
            mapped = self.ids.get((target, value), value)
            if mapped is _GONE:
                return out, column
            out[column] = mapped
        return out, None

    async def reused(self, table: str, row: Mapping[str, Any]) -> str | None:
        """``row`` 指向的编号现在是另一条 (原来那条删了、号被新的用上): 返回那一列."""
        for column, target in references(table):
            value = row.get(column)
            created = self.idents.get((target, value))
            if created is None or (target, value) in self.ids:
                continue
            current = await find_row(self.session, target, {"id": value})
            if current is not None and not _same(current.get("created_at"), created):
                return column
        return None

    def miss(self, table: str, row: Mapping[str, Any], reason: str) -> None:
        self.result.missing.append({"table": table, "id": _ident(table, row), "reason": reason})
        if "id" in row:
            self.ids[(table, row["id"])] = _GONE

    async def parent(self, saved: dict[str, Any]) -> None:
        """连带记下的演员 / 导演 / 标签: 同名的在就指过去, 没有就补回."""
        table, row = saved["t"], dict(saved["row"])
        old = row["id"]
        current = await find_row(self.session, table, {"id": old})
        if current is not None and (
            current.get("name") == row.get("name")
            or (row.get("created_at") is not None and _same(current.get("created_at"), row["created_at"]))
        ):
            if current.get("name") != row.get("name"):  # 同一个条目改过名
                self.renamed.setdefault(table, {})[row["name"]] = current["name"]
            return
        same_name = await find_row(self.session, table, {"name": row["name"]}) if "name" in row else None
        if same_name is not None:
            self.ids[(table, old)] = same_name["id"]
            return
        await self.insert({"t": table, "before": row, "root": True}, keep_id=current is None)
        if self.ids.get((table, old)) is _GONE:
            return
        for child in saved["children"]:
            await self.insert({"t": child["t"], "before": child["row"], "root": False})

    async def insert(self, entry: Mapping[str, Any], keep_id: bool | None = None) -> None:
        table = entry["t"]
        original = entry["before"]
        if table not in SQLModel.metadata.tables:
            self.result.missing.append({"table": table, "id": original.get("id"), "reason": "现在的库里没有这张表了"})
            return
        if lacking := [
            c.name
            for c in table_of(table).columns
            if not c.nullable and c.server_default is None and not c.primary_key and original.get(c.name) is None
        ]:
            self.result.missing.append(
                {"table": table, "id": original.get("id"), "reason": f"留档里缺现在必填的列: {'、'.join(lacking)}"}
            )
            return
        root = bool(entry.get("root"))
        row, lost = self.remap(table, original)
        for column in [c for c in row if c not in table_of(table).columns]:
            del row[column]
            self.result.skipped.append(
                {"table": table, "id": _ident(table, original), "column": column, "reason": "现在的库里没有这一列了"}
            )
        if table == "metadata":
            for column, names in self.renamed.items():
                if isinstance(row.get(column), str) and (listed := json.loads(row[column])):
                    row[column] = json.dumps([names.get(n, n) for n in listed], ensure_ascii=False)
        if lost is not None:
            self.miss(table, original, f"{lost} 指向的对象没有放回来")
            return
        if column := await self.reused(table, original):
            self.miss(table, original, f"{column} 原来指的那一条已经删了, 这个编号现在是另一条")
            return
        for column, target in references(table):
            declared = column in {fk.parent.name for fk in table_of(table).foreign_keys}
            if (
                declared
                and row.get(column) is not None
                and not await find_row(self.session, target, {"id": row[column]})
            ):
                self.miss(table, original, f"{column} 指向的对象已经不在库里")
                return
        if table == "metadata" and (current := await self.same_number(row)):
            await self.adopt_film(original, row, current)
            return
        if table not in _USER_OWNED and row.get("metadata_id") in self.adopted_films:
            return
        if (natural := _ADOPT.get(table)) and (found := await find_row(self.session, table, {natural: row[natural]})):
            await self.adopt(table, original, row, found, root)
            return
        if table == "schedules":
            row["next_run"] = None  # 由调度器重新排下一次: 过期的时间会让它一放回就补跑
        for column in [c for c, v in row.items() if is_hidden(v)]:
            row[column] = row[column].get(MASKED)  # 整列是密钥的置空; 地址 / JSON 里只少了密钥那部分
            if table == "feeds":
                row["enabled"] = 0  # 缺密钥的订阅源先停着, 等用户补上
            self.result.skipped.append(
                {"table": table, "id": _ident(table, original), "column": column, "reason": "旧值不保留, 恢复不了"}
            )
        if has_rowid_id(table):
            use_old = root if keep_id is None else keep_id
            if not use_old or await find_row(self.session, table, {"id": row["id"]}) is not None:
                del row["id"]
        rowid = await insert_row(self.session, table, row)
        if rowid is None:
            self.miss(table, original, "库里已经有同样的一条")
            return
        if has_rowid_id(table):
            row.setdefault("id", rowid)
            self.ids[(table, original["id"])] = row["id"]
        self.done[_done_key(table, original)] = row.get("id")
        self.result.restored += 1
        self.result.inserted.append((table, row, root))
        if table == "libraries":
            self.result.libraries_restored.append(row["id"])
        self.recorder.add({"t": table, "before": None, "after": row, "root": root})

    async def same_number(self, row: Mapping[str, Any]) -> dict[str, Any] | None:
        return await find_row(self.session, "metadata", {"number": row["number"], "variant": row["variant"]})

    async def adopt_film(self, original: Mapping[str, Any], saved: Mapping[str, Any], current: dict[str, Any]) -> None:
        """删掉之后同番号又入了库: 放不回整部, 用户自己加的东西接到现在这部上."""
        self.ids[("metadata", original["id"])] = current["id"]
        self.adopted_films.add(current["id"])
        self.done[_done_key("metadata", original)] = current["id"]
        if saved.get("user_rating") is not None and current.get("user_rating") is None:
            values = {"user_rating": saved["user_rating"]}
            await update_row(self.session, "metadata", {"id": current["id"]}, values)
            self.recorder.add({"t": "metadata", "before": current, "after": {**current, **values}, "root": True})
            self.result.restored += 1
        self.result.notes.append(
            f"{current['number']} 删掉后又入库了: 评论、用户标签、个人评分、文件绑定接到现在这部上, 其余保留现在的"
        )

    async def adopt(
        self, table: str, original: Mapping[str, Any], saved: Mapping[str, Any], current: dict[str, Any], root: bool
    ) -> None:
        """同路径的行已经在: 文件行没绑影片时把绑定与判定放回去; 库的设置保留现在的, 不同的列出来."""
        self.ids[(table, original["id"])] = current["id"]
        if table == "libraries":
            for column, value in saved.items():
                kept = column not in _FILE_FACTS and column in current and not is_hidden(value)
                if kept and not _same(current[column], value):
                    self.skip(table, current["id"], column, "同一路径的库已经重建, 保留现在的设置")
            return
        if current["metadata_id"] is not None:
            if saved["metadata_id"] not in (None, current["metadata_id"]):
                self.skip(table, current["id"], "metadata_id", "之后又绑到别的影片上, 保留现在的值")
            return
        values = {c: v for c, v in saved.items() if c not in _FILE_FACTS and c in current and not _same(current[c], v)}
        if not values:
            return
        await update_row(self.session, table, {"id": current["id"]}, values)
        self.result.restored += 1
        self.recorder.add({"t": table, "before": current, "after": {**current, **values}, "root": root})

    def skip(self, table: str, row_id: Any, column: str, reason: str) -> None:
        self.result.skipped.append({"table": table, "id": row_id, "column": column, "reason": reason})

    async def prefetch(self, entries: list[dict[str, Any]]) -> None:
        wanted: dict[tuple[str, tuple[str, ...]], list[tuple[Any, ...]]] = {}
        for entry in entries:
            table, after = entry["t"], entry["after"]
            if after is not None and entry["before"] is not None and pk_of(table) == ("id",):
                wanted.setdefault((table, tuple(after)), []).append((self.ids.get((table, after["id"]), after["id"]),))
        for (table, columns), keys in wanted.items():
            for (row_id,), row in (await find_rows(self.session, table, keys, columns)).items():
                self.current[table, row_id] = row

    async def locate(self, table: str, row: Mapping[str, Any]) -> dict[str, Any] | None:
        """先按主键找; 找不到 (文件重新扫描过, 编号换了) 再按唯一键. 编号在但入库时间不同的是后来的另一条."""
        wanted, _ = self.remap(table, row)
        key_values = {c: wanted[c] for c in pk_of(table)}
        if "id" in key_values:
            key_values["id"] = self.ids.get((table, row["id"]), row["id"])
        found = self.current.pop((table, key_values["id"]), None) if "id" in key_values else None
        if found is None:
            found = await find_row(self.session, table, key_values)
        if found is not None and ((table, row.get("id")) in self.ids or _same_row(row, found)):
            return found
        for key in unique_keys(table):
            if all(row.get(c) is not None for c in key):
                wanted, lost = self.remap(table, row)
                found = None if lost else await find_row(self.session, table, {c: wanted[c] for c in key})
                if found is not None and (table in _ADOPT or _same_row(row, found)):
                    return found
        return None

    async def revert(self, entry: Mapping[str, Any]) -> None:
        table, before, after = entry["t"], entry["before"], entry["after"]
        current = await self.locate(table, after)
        if current is None:
            self.miss(table, before, "这一行已经不在库里")
            return
        if "id" in before:
            self.ids[(table, before["id"])] = current["id"]
        changed = [c for c in before if c in current and (is_hidden(before[c]) or not _same(before[c], after.get(c)))]
        mapped_before, _ = self.remap(table, before)
        mapped_after, _ = self.remap(table, after)
        values: dict[str, Any] = {}
        for column in changed:
            if column in pk_of(table) or column in _BOOKKEEPING:
                continue
            if column in _KEYED and (merged := _merge_keyed(before[column], after.get(column), current[column])):
                value, kept = merged
                if value != current[column]:
                    values[column] = value
                if not kept:
                    continue
                reason = f"{'、'.join(kept)} 之后又改过, 保留现在的值"
            elif is_hidden(before[column]):
                reason = "旧值不保留, 恢复不了"
            elif _same(current[column], mapped_before[column]):
                continue
            elif not (_same(current[column], after.get(column)) or _same(current[column], mapped_after.get(column))):
                reason = "之后又改过, 保留现在的值"
            elif column == await self.reused(table, {column: before[column]}):
                reason = "原来指的那一条已经删了, 这个编号现在是另一条"
            elif self.ids.get((_target(table, column), before[column])) is _GONE:
                reason = "指向的对象没有放回来"
            else:
                values[column] = mapped_before[column]
                continue
            self.result.skipped.append({"table": table, "id": current.get("id"), "column": column, "reason": reason})
        if not values:
            return
        if table == "schedules":
            values["next_run"] = None
        column_type = table_of(table).columns.get("updated_at")
        if column_type is not None and isinstance(column_type.type, DateTime):
            values["updated_at"] = datetime.now(UTC).replace(tzinfo=None).isoformat(" ")
        key = {c: current[c] for c in pk_of(table)}
        await update_row(self.session, table, key, values)
        self.result.restored += 1
        if table == "metadata":
            self.note_renames(current, values)
        kept = {c: current[c] for c in before if c in current}
        self.recorder.add({"t": table, "before": kept, "after": {**kept, **values}, "root": entry.get("root")})

    def note_renames(self, current: Mapping[str, Any], values: Mapping[str, Any]) -> None:
        for column, kind in _NAMED_COLUMNS.items():
            if column not in values:
                continue
            old, new = current[column], values[column]
            if column == "actors":
                old, new = json.loads(old or "[]"), json.loads(new or "[]")
                pairs = [(a, b) for a, b in zip(old, new, strict=False) if a != b] if len(old) == len(new) else []
                paired = len(old) == len(new)
            else:
                pairs, paired = ([(old, new)], True) if old and new else ([], not old)
            if pairs:
                self.result.films.append(current["id"])
                self.result.renames += [r for a, b in pairs if (r := (kind, a, b)) not in self.result.renames]
            if not paired:
                note = "有影片的名单增减了人或名字, NFO 没有自动改回; 需要的话在影片页重写 NFO"
                if note not in self.result.notes:
                    self.result.notes.append(note)

    async def remove(self, entry: Mapping[str, Any]) -> None:
        """撤掉当时新增的一行."""
        table, after = entry["t"], entry["after"]
        current = await self.locate(table, after)
        if current is None:
            return
        edited = [
            c
            for c, v in after.items()
            if c in current and c not in _BOOKKEEPING and c != "id" and not is_hidden(v) and not _same(current[c], v)
        ]
        if edited:
            for column in edited:
                self.result.skipped.append(
                    {"table": table, "id": current.get("id"), "column": column, "reason": "之后又改过, 这一行不删"}
                )
            return
        pk = pk_of(table)
        if has_rowid_id(table):  # 连同之后挂上来的子表行一起留前像
            await self.recorder.capture(table, [current["id"]])
        else:
            self.recorder.add({"t": table, "before": current, "after": None, "root": entry.get("root")})
        if table == "metadata":  # 放回之后又绑了文件等: 照删影片的做法解绑, 不撞外键
            from ..db.models import Metadata
            from ..db.repos.facet_helpers import cascade_delete_metadata
            from ..db.repos.metadata import _delete_cascading_children

            if film := await self.session.get(Metadata, current["id"], populate_existing=True):
                await cascade_delete_metadata(self.session, film)
                await _delete_cascading_children(self.session, [current["id"]])
                await self.session.flush()
        else:
            await delete_row(self.session, table, {c: current[c] for c in pk})
        self.result.restored += 1


def _merge_keyed(before: Any, after: Any, current: Any) -> tuple[Any, list[str]] | None:
    """三方合并一个按项记账的列; 返回 ``(写回的值, 没改回的键)``, 不是这种形状返回 None."""
    try:
        old, new, now = (json.loads(v) if isinstance(v, str) else v for v in (before, after, current))
    except ValueError:
        return None
    kept: list[str] = []
    if all(isinstance(v, list) for v in (old, new, now)):
        merged: Any = [x for x in now if not (x in new and x not in old)]
        merged += [x for x in old if x not in new and x not in merged]
    elif all(isinstance(v, dict) for v in (old, new, now)):
        merged = dict(now)
        for key in {*old, *new}:
            if old.get(key) == new.get(key):
                continue
            if now.get(key) != new.get(key):
                if now.get(key) != old.get(key):
                    kept.append(str(key))
            elif key in old:
                merged[key] = old[key]
            else:
                merged.pop(key, None)
    else:
        return None
    return (current if merged == now else json.dumps(merged, ensure_ascii=False)), sorted(kept)


def _same_row(saved: Mapping[str, Any], current: Mapping[str, Any]) -> bool:
    """编号会被复用: 两边都有入库时间时以它认是不是同一条."""
    created = saved.get("created_at")
    return created is None or "created_at" not in current or _same(created, current["created_at"])


def _done_key(table: str, row: Mapping[str, Any]) -> str:
    return json.dumps([table, _ident(table, row)], ensure_ascii=False, default=str)


def _target(table: str, column: str) -> str:
    return dict(references(table)).get(column, "")


async def restore(session: AsyncSession, record_id: int) -> RestoreResult | None:
    """在调用方的写事务里放回并提交; 记录不存在返回 None, 不能恢复抛 ``RestoreBlocked``. 放回过的不重复做."""
    record = await session.get(UndoRecord, record_id)
    if record is None:
        return None
    if record.restored_at is not None:
        return RestoreResult(already=True)
    if record.blocked_reason:
        raise RestoreBlocked(record.blocked_reason)
    directory = undo_dir(session)
    try:
        body = await asyncio.to_thread(read_archive, directory, record.file)
    except OSError as exc:
        raise RestoreBlocked("留档文件坏了或不在了 (可能已按保留期限清掉)") from exc
    result = RestoreResult()
    async with recording(
        session,
        kind=record.kind,
        title=f"恢复: {record.title}",
        action="restore",
        entity=record.entity,
        entity_id=record.entity_id,
        batch=record.batch and f"restore-{record.batch}",
    ) as recorder:
        restorer = _Restorer(session, recorder, result)
        restorer.idents = {(t, i): created for t, i, created in body.get("idents", [])}
        restorer.done = json.loads(record.restored_note or "{}").get("done", {})  # 上次只放回了一部分
        entries = _ordered(body["entries"])
        for saved in body.get("parents", []):
            await restorer.parent(saved)
        for entry in entries:
            if entry["after"] is None:
                table, before = entry["t"], entry["before"]
                if (key := _done_key(table, before)) in restorer.done:
                    if "id" in before:
                        restorer.ids[(table, before["id"])] = restorer.done[key]
                    continue
                await restorer.insert(entry)
        await restorer.prefetch(entries)
        for entry in entries:
            if entry["after"] is not None and entry["before"] is not None:
                await restorer.revert(entry)
        for entry in reversed(entries):
            if entry["before"] is None:
                await restorer.remove(entry)
        if body.get("payload") and (handler := HANDLERS.get(record.kind)):
            await handler(session, record, body["payload"], result)
        await session.flush()
        await finish_restore(session, record, result)
        # 只放回一部分: 不算已恢复, 可以再点, 超容量清理也不当它恢复过
        complete = not result.missing and bool(result.restored or restorer.done or not result.skipped)
        if complete or restorer.done:
            record.restored_at = datetime.now(UTC) if complete else None
            note = {k: v for k, v in asdict(result).items() if k in ("restored", "missing", "skipped", "notes")}
            note["done"] = restorer.done
            record.restored_note = json.dumps(note, ensure_ascii=False, default=str)
            session.add(record)
        new = await recorder.commit()
        result.record_id = new.id if new is not None else None
    return result
