"""(fork) 按一条撤销记录放回. 放回本身也记一条, 可以再撤回去.

- 删掉的行写回: 原编号空着就用原编号, 被占就换新号, 指向它的列跟着改; 连带行的 ``id`` 一律换新.
- 改过的行: 现在的值还等于改后的值才改回; 之后又被改过的列跳过并逐列列出.
- 新增的行删掉 (之后又改过的不删).
"""

import asyncio
import json
import os
import time
from collections.abc import Awaitable, Callable, Mapping
from contextlib import AbstractAsyncContextManager
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime
from functools import cache
from graphlib import CycleError, TopologicalSorter
from itertools import batched, groupby
from pathlib import Path
from typing import Any

from sqlalchemy import DateTime, text
from sqlmodel import SQLModel
from sqlmodel.ext.asyncio.session import AsyncSession

from ..db.undo_models import UndoRecord
from .capture import Recorder, recording
from .finish import finish_restore
from .rows import (
    delete_row,
    delete_rows,
    find_row,
    find_rows,
    has_rowid_id,
    insert_row,
    pk_of,
    references,
    referencing,
    select_rows,
    table_of,
    unique_keys,
    update_row,
)
from .store import MASKED, ArchiveBroken, is_hidden, read_archive, undo_dir
from .trash_back import move_away, move_back, why_absent

_BOOKKEEPING = frozenset({"updated_at", "operator"})
_ADOPT = {"libraries": "path", "media_files": "path"}
"""写回前按这一列找现成的行: 删库后按原路径重建、文件重新扫描过, 绑定要对到现在的行上."""
_FILE_FACTS = frozenset({"id", "path", "path_key", "library_id", "oshash", "size", "created_at", "updated_at"})
"""认领现成的文件行时不动的列: 身份与磁盘上量出来的."""
_GONE = object()
_NAMED_COLUMNS = {
    "actors": "actor",
    "directors": "director",
    "tags": "tag",
    "studio": "studio",
    "publisher": "publisher",
    "series": "series",
}
"""NFO 里写着名字文本的影片列."""
_USER_OWNED = frozenset({"comments", "metadata_user_tags", "media_files"})
"""同番号已重新入库时, 只把这些 (和个人评分) 接到现在的片上; 名单、审核等按现在的."""
_KEYED = frozenset({"locked_fields", "user_locked_fields", "field_sources", "external_ids"})
"""按项记账的列表 / 字典列: 只改回这条记录动过的项, 别的项保留现在的值. 某个字段的值没改回时, 它的项也不动."""
_BASIS_SUFFIX = "#basis"
"""同 ``aggregate.actor_basis.BASIS_SUFFIX``: ``field_sources`` 里一个字段的依据项."""
_LISTED = {"actors": "metadata_actors", "directors": "metadata_directors", "tags": "metadata_tags"}
"""影片的名单列与它的关联表: 名单按项合并; 名单没放回时关联也不放."""
_LINK_FK = {"metadata_actors": "actor_id", "metadata_directors": "director_id", "metadata_tags": "tag_id"}
_SCALARS = {"studios": "studio", "publishers": "publisher", "series": "series"}
_IDENTITY = {"metadata": "created_at", "actors": "created_at", "media_files": "created_at", "libraries": "path"}
"""编号会被复用的表: 按哪一列认是不是原来那一条 (媒体库表没有入库时间, 用路径)."""
_USER_CHILDREN = frozenset({"comments", "metadata_user_tags", "actor_user_tags", "actor_corrections"})
"""级联删除但装着用户内容的子表: 撤回新增行时有它们挂着就不删."""
_REWRITTEN = frozenset({"actor_aliases"})
"""改一次就整组删掉重写的子表: 行的编号没有意义 (新行还可能捡到别人刚腾出的号), 只按唯一键认行."""
_ADOPTION = ("adopted", "adopted_fingerprint")
"""演员身份判定 ``detail`` 里「采用来源」写的项: 之后刮削会重写别的项, 退回时单独去掉这两项."""
_REMOVE_BATCH = 100
HOLD_SECONDS = 4.0
"""分批放回: 一个写事务最多占这么久就先提交一次, 别的进程才写得进库."""
YIELD_SECONDS = 0.25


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
    merges_undone: list[tuple[str, list[Any]]] = field(default_factory=list)
    """撤掉的分类合并 ``(分类, 改回的影片)``: 调用方同步 NFO (不进应答)."""
    record_id: int | None = None
    """这次放回自己的记录号 (用它可以再撤回去)."""
    inserted: list[tuple[str, dict[str, Any], bool]] = field(default_factory=list)
    """写回的行 ``(表, 行, 是否根行)``, 供调用方做收尾 (不进应答)."""
    reverted: list[tuple[str, dict[str, Any], dict[str, Any]]] = field(default_factory=list)
    """(fork) 改回的审核结论行 ``(表, 放回前, 放回后)``, 调用方照界面处理那样接着重算 (不进应答)."""


type Handler = Callable[[AsyncSession, UndoRecord, dict[str, Any], RestoreResult], Awaitable[None]]

HANDLERS: dict[str, Handler] = {}
"""库外内容 (``payload``) 的放回办法, 按记录 ``kind`` 登记."""


class RestoreBlocked(Exception):
    """这条记录不能在程序里恢复."""


@dataclass(slots=True)
class ReturnedFiles:
    """(fork) 进过回收目录的记录: 写事务外搬回文件、看过原位的结果 (网络盘没响应时不能占着写锁等)."""

    going: set[str]
    """这次从回收目录搬回的原路径."""
    unmoved: dict[str, str]
    """没搬回原位的 ``原路径 -> 原因``."""
    absent: dict[str, str | None]
    """记录里每个文件行的原路径 -> 不该放回的原因 (没搬回、原位没有文件); None 为在."""
    replaced: dict[str, str | None]
    """原路径 -> 原位是另一个文件的说明; 同一路径的行已经在时不看它."""
    brought: list[list[str]] = field(default_factory=list)
    """(fork, Q305) 已经从回收目录搬回原位的 ``(原路径, 回收目录里的路径)``."""
    sent: list[list[str]] = field(default_factory=list)
    """(fork, Q305) 撤销放回时已经挪回回收目录的, 同上."""
    stuck: dict[str, str] = field(default_factory=dict)
    """(fork, Q305) 没挪进回收目录的 ``原路径 -> 原因``: 它下面的文件行不撤."""

    def holding(self, path: str) -> bool:
        return any(str(p) in self.stuck for p in (Path(path), *Path(path).parents))


@cache
def _rank() -> dict[str, int]:
    """被指向的表排在前面; 没声明外键的软引用也算 (逐片规则等要等影片拿到新编号)."""
    graph = {name: {t for _, t in references(name) if t != name} for name in SQLModel.metadata.tables}
    try:
        names = list(TopologicalSorter(graph).static_order())
    except CycleError:
        names = [t.name for t in SQLModel.metadata.sorted_tables]
    return {name: i for i, name in enumerate(names)}


def _ordered(entries: list[dict[str, Any]]) -> list[dict[str, Any]]:
    rank = _rank()  # 没有的表排最后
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
        """写回过的行 -> 它现在的编号 (认编号的表另带认人的值): 只放回一部分的记录再点时不重复写."""
        self.written: set[tuple[str, int]] = set()
        """放回时写进去的行 ``(表, 现在的编号)``, 含上次放回的: 它们不是「删除没提交而一直在」的行."""
        self.returned: set[str] = set()
        """从回收目录搬回来过的原路径, 含上次放回的."""
        self.adopted: dict[str, list[Any]] = {}
        """原影片编号 -> 接到的那部 ``[编号, 入库时间]``."""
        self.blocked_links: set[tuple[str, Any]] = set()
        """``(关联表, 影片)``: 名单没放回, 关联也不放."""
        self.merged_lists: set[tuple[str, Any]] = set()
        self.renamed_back: list[tuple[str, int, str, str]] = []
        """放回时改回名字的分类实体 ``(表, 编号, 现名, 改回的名)``."""
        self.stale_aliases: set[Any] = set()
        """别名在这条记录之后又改过的演员: 别名整组不动."""
        self.stopped_tasks = 0
        self.files: ReturnedFiles | None = None
        """文件进过回收目录的记录才有."""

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
            known = self.idents.get((target, value))
            if known is None or (target, value) in self.ids:
                continue
            current = await find_row(self.session, target, {"id": value})
            if current is not None and not _same(current.get(_IDENTITY.get(target, "created_at")), known):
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

    def prepare(self, table: str, original: Mapping[str, Any]) -> dict[str, Any] | None:
        """留档的行换成现在的库能写的样子 (去掉没了的列、编号换成现在的); 写不了时记下原因并返回 None."""
        if table not in SQLModel.metadata.tables:
            self.result.missing.append({"table": table, "id": original.get("id"), "reason": "现在的库里没有这张表了"})
            return None
        if lacking := [
            c.name
            for c in table_of(table).columns
            if not c.nullable and c.server_default is None and not c.primary_key and original.get(c.name) is None
        ]:
            self.result.missing.append(
                {"table": table, "id": original.get("id"), "reason": f"留档里缺现在必填的列: {'、'.join(lacking)}"}
            )
            return None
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
            return None
        return row

    async def blocked(self, table: str, original: Mapping[str, Any], row: Mapping[str, Any]) -> bool:
        """编号被别的条目用了、或指向的对象已经不在: 记下并不写."""
        if column := await self.reused(table, original):
            self.miss(table, original, f"{column} 原来指的那一条已经删了, 这个编号现在是另一条")
            return True
        for column, target in references(table):
            declared = column in {fk.parent.name for fk in table_of(table).foreign_keys}
            if (
                declared
                and row.get(column) is not None
                and not await find_row(self.session, target, {"id": row[column]})
            ):
                self.miss(table, original, f"{column} 指向的对象已经不在库里")
                return True
        return False

    async def joined(self, table: str, original: Mapping[str, Any], row: Mapping[str, Any], root: bool) -> bool:
        """现成的行接得上 (或不该再写) 时返回 True: 不另写一行."""
        if table == "metadata" and (current := await self.same_number(row)):
            await self.adopt_film(original, row, current)
            return True
        if table not in _USER_OWNED and row.get("metadata_id") in self.adopted_films:
            return True
        if table == "cloud115_originals" and (
            found := await find_row(self.session, table, {"source_id": row["source_id"]})
        ):
            await self.adopt_original(original, row, found, root)
            return True
        if (natural := _ADOPT.get(table)) and (found := await find_row(self.session, table, {natural: row[natural]})):
            await self.adopt(table, original, row, found, root)
            return True
        return False

    def defuse(self, table: str, original: Mapping[str, Any], row: dict[str, Any]) -> None:
        """写回前改掉放回后会自己动起来的值和没保留的密钥."""
        if table == "schedules":
            row["next_run"] = None  # 由调度器重新排下一次: 过期的时间会让它一放回就补跑
        if table == "tasks" and str(row.get("status", "")).lower() in ("queued", "running"):
            # 放回来的任务只是记录, 不让它自己跑起来; 插入时就改: 分批提交后中途断电也不会被认领
            row["status"] = "FAILED" if str(row["status"]).isupper() else "failed"
            self.stopped_tasks += 1
        for column in [c for c, v in row.items() if is_hidden(v)]:
            row[column] = row[column].get(MASKED)  # 整列是密钥的置空; 地址 / JSON 里只少了密钥那部分
            if table == "feeds":
                row["enabled"] = 0  # 缺密钥的订阅源先停着, 等用户补上
            self.result.skipped.append(
                {"table": table, "id": _ident(table, original), "column": column, "reason": "旧值不保留, 恢复不了"}
            )

    async def assign_id(self, table: str, row: dict[str, Any], use_old: bool) -> None:
        """原编号能用就留着, 否则换新号."""
        if use_old and row["id"] >= 0 and await find_row(self.session, table, {"id": row["id"]}) is None:
            return
        del row["id"]
        if table == "media_files":
            from ..db.repos.organize_intents import reserved_media_id  # 顶层导入会和仓库层成环

            if reserved := await reserved_media_id(self.session):
                row["id"] = reserved

    async def insert(self, entry: Mapping[str, Any], keep_id: bool | None = None) -> None:
        table = entry["t"]
        original = entry["before"]
        if (row := self.prepare(table, original)) is None:
            return
        root = bool(entry.get("root"))
        if await self.blocked(table, original, row) or await self.joined(table, original, row, root):
            return
        self.defuse(table, original, row)
        if has_rowid_id(table):
            # (fork, Q626) 文件行尽量用回原编号: 留下的整理意图按编号找它
            use_old = (root or table == "media_files") if keep_id is None else keep_id
            await self.assign_id(table, row, use_old)
        rowid = await insert_row(self.session, table, row)
        if rowid is None:
            if table in _LINK_FK:  # 关联已经在 (重刮又挂上了)
                self.done[_done_key(table, original)] = None
                return
            self.miss(table, original, "库里已经有同样的一条")
            return
        if has_rowid_id(table):
            row.setdefault("id", rowid)
            self.ids[(table, original["id"])] = row["id"]
            self.written.add((table, row["id"]))
        self.done[_done_key(table, original)] = self.identity(table, row)
        self.result.restored += 1
        self.result.inserted.append((table, row, root))
        if table == "libraries":
            self.result.libraries_restored.append(row["id"])
        self.recorder.add({"t": table, "before": None, "after": row, "root": root})

    def identity(self, table: str, row: Mapping[str, Any]) -> Any:
        column = _IDENTITY.get(table)
        return row.get("id") if column is None else [row.get("id"), row.get(column)]

    async def same_number(self, row: Mapping[str, Any]) -> dict[str, Any] | None:
        """番号按程序认番号的规则比 (不分大小写, 同唯一索引)."""
        conn = await self.session.connection()
        found = await conn.execute(
            text("SELECT * FROM metadata WHERE number = :n COLLATE NOCASE AND variant IS :v LIMIT 1"),
            {"n": row["number"], "v": row["variant"]},
        )
        current = found.mappings().first()
        return dict(current) if current is not None else None

    async def reload(self, note: Mapping[str, Any], entries: list[dict[str, Any]]) -> None:
        """接着上次放回: 记着的编号现在还是原来那一条才认."""
        self.done = dict(note.get("done", {}))
        self.adopted = dict(note.get("adopted", {}))
        for old, (new, created) in list(self.adopted.items()):
            current = await find_row(self.session, "metadata", {"id": new})
            if current is not None and _same(current.get("created_at"), created):
                continue
            del self.adopted[old]  # 接过去的那部又删了: 挂在它上面的跟着没了, 按整部重新放回
            for entry in entries:
                row = entry["before"]
                if entry["after"] is None and str(row.get("metadata_id")) == old:
                    self.done.pop(_done_key(entry["t"], row), None)
        for key, value in self.done.items():
            table, ident = json.loads(key)
            new = value[0] if isinstance(value, list) else value
            if isinstance(new, int):
                self.written.add((table, new))
            column = _IDENTITY.get(table)
            if column is None or not isinstance(value, list):
                continue
            current = await find_row(self.session, table, {"id": value[0]})
            if current is None or not _same(current.get(column), value[1]):
                self.ids[(table, ident)] = _GONE  # 上次放回的又删了: 那次删除另有记录, 从那条恢复

    async def adopt_film(self, original: Mapping[str, Any], saved: Mapping[str, Any], current: dict[str, Any]) -> None:
        """删掉之后同番号又入了库: 放不回整部, 用户自己加的东西接到现在这部上."""
        self.ids[("metadata", original["id"])] = current["id"]
        self.adopted_films.add(current["id"])
        self.adopted[str(original["id"])] = [current["id"], current["created_at"]]
        locked = {
            f
            for column in ("locked_fields", "user_locked_fields")
            for f in json.loads(saved.get(column) or "[]")
            if f in current and not _same(current[f], saved.get(f))
        }
        if locked:
            self.result.missing.append(
                {
                    "table": "metadata",
                    "id": original["id"],
                    "reason": f"手改过的 {'、'.join(sorted(locked))} 没回来, 现在这部保留现在的值;"
                    " 要整部放回, 先删掉现在这部再点恢复",
                }
            )
        if saved.get("user_rating") is not None and current.get("user_rating") is None:
            values = {"user_rating": saved["user_rating"]}
            await update_row(self.session, "metadata", {"id": current["id"]}, values)
            self.recorder.add({"t": "metadata", "before": current, "after": {**current, **values}, "root": True})
            self.result.restored += 1
        self.result.notes.append(
            f"{current['number']} 删掉后又入库了: 评论、用户标签、个人评分、文件绑定接到现在这部上, 其余保留现在的"
        )

    async def adopt_original(
        self, original: Mapping[str, Any], saved: Mapping[str, Any], current: dict[str, Any], root: bool
    ) -> None:
        """(fork, Q627) 同步删掉后又挑中了同一份原档: 还没做过的, 把问题与处理结果放回现在这一行."""
        table = "cloud115_originals"
        self.ids[(table, original["id"])] = current["id"]
        columns = ("status", "step", "problem", "detail", "accepted")
        values = {c: saved[c] for c in columns if c in saved and not _same(current[c], saved[c])}
        if not values:
            return
        fresh = str(current["status"]).lower() in ("pending", "problem") and current["accepted"] in ("[]", None)
        if not fresh:
            self.skip(table, current["id"], "status", "这一份之后又处理过, 保留现在的值")
            return
        await update_row(self.session, table, {"id": current["id"]}, values)
        self.result.restored += 1
        self.recorder.add({"t": table, "before": current, "after": {**current, **values}, "root": root})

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

    async def restore_row(self, entry: Mapping[str, Any]) -> None:
        """写回一条删掉的行 (上次写过的不重复写)."""
        table, before = entry["t"], entry["before"]
        if entry.get("halfway"):  # 半成品留档: 记下了前像, 删除那一步没提交, 行可能还在
            key = unique_keys(table)[0] if table in _REWRITTEN else pk_of(table)
            if await find_row(self.session, table, {c: before[c] for c in key}):
                return
        if (key := _done_key(table, before)) in self.done:
            if "id" in before and (table, before["id"]) not in self.ids:
                value = self.done[key]
                self.ids[(table, before["id"])] = value[0] if isinstance(value, list) else value
            return
        if table == "media_files" and self.files is not None:
            why = self.files.absent.get(before["path"])
            # 同一路径的行已经在 (原位换过一份又扫进了库): 照常认领, 不比大小
            if why is None and not await find_row(self.session, table, {"path": before["path"]}):
                why = self.files.replaced.get(before["path"])
            if why:
                self.miss(table, before, why)
                return
        if table in _LINK_FK:
            film = self.ids.get(("metadata", before.get("metadata_id")), before.get("metadata_id"))
            if (table, film) in self.blocked_links:
                self.miss(table, before, "影片的名单之后改过没放回, 关联也不放")
                return
        if table == "actor_aliases" and self.stale(before["actor_id"]):
            self.skip(table, before.get("id"), "name", f"别名「{before.get('name')}」: 之后改过别名, 保留现在的")
            return
        if await self.still_there(table, before):
            return
        await self.insert(entry)

    async def still_there(self, table: str, row: Mapping[str, Any]) -> bool:
        """编号相同、除 ``updated_at`` 外整行相同的行还在: 就是它 (删除那一步没提交就断了), 当作已经在, 不算冲突也不再写一份.

        放回时写进去的行不算: 换了新编号的前一行会正好落在后一行的旧编号上, 同一批写入的入库时间也相同.

        按路径认领的表 (``_ADOPT``) 另有接回绑定的规则, 整组重写的子表 (``_REWRITTEN``) 编号没有意义."""
        if table in _ADOPT or table in _REWRITTEN or table not in SQLModel.metadata.tables:
            return False
        ident, created = row.get("id"), row.get("created_at")
        if created is None or not has_rowid_id(table) or not isinstance(ident, int) or ident < 0:
            return False
        if (table, ident) in self.written:
            return False
        current = await find_row(self.session, table, {"id": ident})
        wanted, lost = self.remap(table, row)
        if current is None or lost is not None:
            return False
        if any(
            column != "updated_at" and column in current and not is_hidden(value) and not _same(current[column], value)
            for column, value in wanted.items()
        ):
            return False
        self.ids[(table, ident)] = ident
        self.done[_done_key(table, row)] = self.identity(table, current)
        return True

    def stale(self, actor: Any) -> bool:
        return self.ids.get(("actors", actor), actor) in self.stale_aliases

    async def find_stale_aliases(self, entries: list[dict[str, Any]], after: Mapping[str, Any] | None) -> None:
        """别名是整表替换的: 现在的别名不是这条记录写完时的样子, 就整组不动 (也不解它的锁)."""
        if after is not None:
            for actor, names in after.items():
                rows = await select_rows(self.session, "actor_aliases", "actor_id", [int(actor)])
                if sorted(r["name"] for r in rows) != sorted(names):
                    self.stale_aliases.add(int(actor))
            return
        for entry in entries:  # 没记改后名单的记录: 当时加的行不在了就算改过
            row = entry["after"]
            if entry["t"] == "actor_aliases" and entry["before"] is None:
                key = {"actor_id": row["actor_id"], "name": row["name"]}
                if await find_row(self.session, "actor_aliases", key) is None:
                    self.stale_aliases.add(row["actor_id"])

    async def aliases_now(self, entries: list[dict[str, Any]]) -> dict[str, list[str]]:
        """放回改过别名的演员现在的名单, 记进这次放回的记录 (撤回时比)."""
        out: dict[str, list[str]] = {}
        for saved in {(e["before"] or e["after"])["actor_id"] for e in entries if e["t"] == "actor_aliases"}:
            actor = self.ids.get(("actors", saved), saved)
            if actor is not _GONE and actor not in self.stale_aliases:
                rows = await select_rows(self.session, "actor_aliases", "actor_id", [actor])
                out[str(actor)] = [r["name"] for r in rows]
        return out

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
        if table in _REWRITTEN:  # 编号没有意义, 放回过的行入库时间又和改后的不同: 只按唯一键认
            return await find_row(self.session, table, {c: wanted[c] for c in unique_keys(table)[0]})
        key_values = {c: wanted[c] for c in pk_of(table)}
        if "id" in key_values:
            key_values["id"] = self.ids.get((table, row["id"]), row["id"])
        found = self.current.pop((table, key_values["id"]), None) if "id" in key_values else None
        if found is None:
            found = await find_row(self.session, table, key_values)
        if found is not None and ((table, row.get("id")) in self.ids or _same_row(table, wanted, found)):
            return found
        for key in unique_keys(table):
            if all(row.get(c) is not None for c in key):
                wanted, lost = self.remap(table, row)
                found = None if lost else await find_row(self.session, table, {c: wanted[c] for c in key})
                if found is not None and (table in _ADOPT or _same_row(table, wanted, found)):
                    return found
        return None

    async def revert(self, entry: Mapping[str, Any]) -> None:
        table, before, after = entry["t"], entry["before"], entry["after"]
        if table == "actor_aliases" and self.stale(before["actor_id"]):
            return
        if (current := await self.revert_target(table, before, after)) is None:
            return
        if "id" in before:
            self.ids[(table, before["id"])] = current["id"]
        changed = [c for c in before if c in current and (is_hidden(before[c]) or not _same(before[c], after.get(c)))]
        mapped_before, _ = self.remap(table, before)
        values: dict[str, Any] = {}
        frozen = self.frozen_fields(table, after, current)
        for column in changed:
            if column in pk_of(table) or column in _BOOKKEEPING:
                continue
            await self.revert_column(table, column, entry, current, mapped_before, frozen, values)
        if values:
            await self.apply_revert(entry, current, values)

    async def revert_target(
        self, table: str, before: Mapping[str, Any], after: Mapping[str, Any]
    ) -> dict[str, Any] | None:
        """要改回的那一行现在的样子; 改不了时记下原因并返回 None."""
        current = await self.locate(table, after)
        if current is None:
            self.miss(table, before, "这一行已经不在库里")
            return None
        if table == "duplicate_reviews" and any(  # (fork) 文件没放回来的, 不退回成一条没有文件的待审
            self.ids.get(("media_files", before.get(c))) is _GONE for c in ("media_file_id", "other_media_file_id")
        ):
            self.miss(table, before, "它的文件没有放回来, 审核项保持已处理")
            return None
        return current

    def frozen_fields(self, table: str, after: Mapping[str, Any], current: Mapping[str, Any]) -> set[str]:
        """值在这条记录之后又改过的字段: 它的锁、来源也不动."""
        mapped_after, _ = self.remap(table, after)
        frozen = {
            c
            for c, v in after.items()
            if c in current
            and c not in _KEYED
            and c not in _BOOKKEEPING
            and c not in pk_of(table)
            and not is_hidden(v)
            and not (_same(current[c], v) or _same(current[c], mapped_after.get(c)))
        }
        if table == "actors" and current.get("id") in self.stale_aliases:
            frozen.add("aliases")
        return frozen

    async def revert_column(
        self,
        table: str,
        column: str,
        entry: Mapping[str, Any],
        current: Mapping[str, Any],
        mapped_before: Mapping[str, Any],
        frozen: set[str],
        values: dict[str, Any],
    ) -> None:
        """一列怎么改回: 能改的写进 ``values``, 改不回的记下原因."""
        before, after = entry["before"], entry["after"]
        if column in _KEYED and (merged := _merge_keyed(before[column], after.get(column), current[column], frozen)):
            value, kept = merged
            if value != current[column]:
                values[column] = value
            if kept:
                self.keep_column(table, column, current, f"{'、'.join(kept)} 之后又改过, 保留现在的值")
            return
        if is_hidden(before[column]):
            self.keep_column(table, column, current, "旧值不保留, 恢复不了")
            return
        if _same(current[column], mapped_before[column]):
            return
        mapped_after, _ = self.remap(table, after)
        if not (_same(current[column], after.get(column)) or _same(current[column], mapped_after.get(column))):
            self.revert_changed(table, column, entry, current, values)
        elif column == await self.reused(table, {column: before[column]}):
            self.keep_column(table, column, current, "原来指的那一条已经删了, 这个编号现在是另一条")
        elif self.ids.get((_target(table, column), before[column])) is _GONE:
            self.keep_column(table, column, current, "指向的对象没有放回来")
        else:
            values[column] = mapped_before[column]

    def revert_changed(
        self,
        table: str,
        column: str,
        entry: Mapping[str, Any],
        current: Mapping[str, Any],
        values: dict[str, Any],
    ) -> None:
        """这一列之后又改过: 能按项合并的合并, 否则保留现在的值."""
        before, after = entry["before"], entry["after"]
        if table == "actor_identity_records" and column == "detail":
            if not _same(value := _adoption_as(before[column], current[column]), current[column]):
                values[column] = value
            return
        listed = self.merge_list(column, before, after, current) if table == "metadata" else None
        if listed is not None:
            self.merged_lists.add((_LISTED[column], current["id"]))
            values[column] = listed
            return
        self.keep_column(table, column, current, "之后又改过, 保留现在的值")

    def keep_column(self, table: str, column: str, current: Mapping[str, Any], reason: str) -> None:
        if table == "metadata" and column in _LISTED:
            self.blocked_links.add((_LISTED[column], current["id"]))
        if not (table in _LINK_FK and column == "position"):  # 关联的次序跟着名单走
            self.result.skipped.append({"table": table, "id": current.get("id"), "column": column, "reason": reason})

    async def apply_revert(self, entry: Mapping[str, Any], current: dict[str, Any], values: dict[str, Any]) -> None:
        table, before = entry["t"], entry["before"]
        if table == "schedules":
            values["next_run"] = None
        column_type = table_of(table).columns.get("updated_at")
        if column_type is not None and isinstance(column_type.type, DateTime):
            values["updated_at"] = datetime.now(UTC).replace(tzinfo=None).isoformat(" ")
        key = {c: current[c] for c in pk_of(table)}
        await update_row(self.session, table, key, values)
        self.result.restored += 1
        if table in ("costar_records", "actor_identity_records"):  # (fork)
            self.result.reverted.append((table, dict(current), {**current, **values}))
        if table == "metadata":
            self.note_renames(current, values)
        if "name" in values and (table in _SCALARS or table in ("actors", "directors", "tags")):
            self.renamed_back.append((table, current["id"], current["name"], values["name"]))
        keep = {*before, "id", "created_at"}
        kept = {c: current[c] for c in current if c in keep}
        self.recorder.add({"t": table, "before": kept, "after": {**kept, **values}, "root": entry.get("root")})

    def merge_list(
        self, column: str, before: Mapping[str, Any], after: Mapping[str, Any], current: Mapping[str, Any]
    ) -> str | None:
        """名单之后又改过时按项放回: 删掉的人 / 标签加回去, 改了的名字换回去. 用户之后锁了这一列的不动."""
        if column not in _LISTED:
            return None
        now, then = (json.loads(r.get("user_locked_fields") or "[]") for r in (current, after))
        if column in now and column not in then:
            return None
        merged = _merge_names(before[column], after.get(column), current[column])
        return None if merged is None else json.dumps(merged, ensure_ascii=False)

    async def align_links(self) -> None:
        """按项合并过的名单: 关联的次序照名单排."""
        for table, film in sorted(self.merged_lists - self.blocked_links):
            column = next(c for c, link in _LISTED.items() if link == table)
            if "position" not in table_of(table).columns:
                continue
            found = await find_row(self.session, "metadata", {"id": film})
            conn = await self.session.connection()
            for index, name in enumerate(json.loads(found[column] or "[]") if found else []):
                await conn.execute(
                    text(
                        f'UPDATE "{table}" SET position = :p WHERE metadata_id = :m'
                        f' AND {_LINK_FK[table]} IN (SELECT id FROM "{column}" WHERE name = :n)'
                    ),
                    {"p": index, "m": film, "n": name},
                )

    async def follow_renames(self) -> None:
        """改名之后入库或又改过名单的片还写着新名: 那个名字已经没有实体了, 一起改回."""
        for table, entity_id, old, new in self.renamed_back:
            if await find_row(self.session, table, {"name": old}) is not None:
                continue
            conn = await self.session.connection()
            column = _SCALARS.get(table, table)
            if table in _SCALARS:
                found = await conn.execute(text(f"SELECT id FROM metadata WHERE {column} = :n"), {"n": old})
            else:
                link = _LISTED[column]
                sql = f'SELECT metadata_id FROM "{link}" WHERE {_LINK_FK[link]} = :i'
                found = await conn.execute(text(sql), {"i": entity_id})
            done: list[str] = []
            kept: list[str] = []
            for film in await select_rows(self.session, "metadata", "id", [r[0] for r in found.all()]):
                value = new
                if table not in _SCALARS:
                    names = json.loads(film[column] or "[]")
                    if old not in names:
                        continue
                    value = json.dumps(list(dict.fromkeys(new if n == old else n for n in names)), ensure_ascii=False)
                if column in json.loads(film.get("user_locked_fields") or "[]"):
                    kept.append(film["number"])
                    continue
                await update_row(self.session, "metadata", {"id": film["id"]}, {column: value})
                self.note_renames(film, {column: value})
                before = {c: film[c] for c in ("id", "number", "variant", "created_at", column)}
                after = {**before, column: value}
                self.recorder.add({"t": "metadata", "before": before, "after": after, "root": False})
                self.result.restored += 1
                done.append(film["number"])
            for numbers, what in (
                (done, f"改名之后入库或改过的影片也改回了「{new}」"),
                (kept, f"影片手改过这一项, 还写着「{old}」, 没有改"),
            ):
                if numbers:
                    shown = "、".join(numbers[:10]) + (" 等" if len(numbers) > 10 else "")
                    self.result.notes.append(f"{len(numbers)} 部{what}: {shown}")

    def note_renames(self, current: Mapping[str, Any], values: Mapping[str, Any]) -> None:
        for column, kind in _NAMED_COLUMNS.items():
            if column not in values:
                continue
            old, new = current[column], values[column]
            if column in _LISTED:
                old, new = json.loads(old or "[]"), json.loads(new or "[]")
                gone, back = [n for n in old if n not in new], [n for n in new if n not in old]
                # 一样多且次序对得上的算改名, 否则一边删一边加回
                if len(old) == len(new):
                    pairs = [(a, b) for a, b in zip(old, new, strict=True) if a in gone and b in back]
                else:
                    pairs = []
                pairs += [(a, "") for a in gone if a not in {p[0] for p in pairs}]
                pairs += [("", b) for b in back if b not in {p[1] for p in pairs}]
            else:
                pairs = [(old or "", new or "")] if (old or "") != (new or "") else []
            if pairs:
                self.result.films.append(current["id"])
                self.result.renames += [r for a, b in pairs if (r := (kind, a, b)) not in self.result.renames]

    async def remove(self, entry: Mapping[str, Any]) -> None:
        """撤掉当时新增的一行."""
        table, after = entry["t"], entry["after"]
        if table == "actor_aliases" and self.stale(after["actor_id"]):
            self.skip(table, after.get("id"), "name", f"别名「{after.get('name')}」: 之后改过别名, 保留现在的")
            return
        current = await self.locate(table, after)
        if current is None or self.edited_since(table, after, current):
            return
        pk = pk_of(table)
        if table != "metadata" and has_rowid_id(table) and (held := await self.children(table, current["id"])):
            reason = f"之后又挂上了新内容 ({'、'.join(held)}), 这一行不删"
            self.result.skipped.append({"table": table, "id": current["id"], "column": "id", "reason": reason})
            return
        if (column := _SCALARS.get(table)) and await select_rows(self.session, "metadata", column, [current["name"]]):
            # 片商 / 发行商 / 系列按名字挂在影片上, 没有编号引用可查
            self.skip(table, current["id"], "id", "还有影片在用, 这一行不删")
            return
        if has_rowid_id(table):  # 连同之后挂上来的子表行一起留前像
            await self.recorder.capture_deleted(table, [current["id"]])
        else:
            self.recorder.add({"t": table, "before": current, "after": None, "root": entry.get("root")})
        if table == "metadata":  # 放回之后又绑了文件等: 照删影片的做法解绑, 不撞外键
            from ..db.models import Metadata  # 与下两行一起, 和仓库层成环
            from ..db.repos.facet_helpers import cascade_delete_metadata  # 顶层导入会和仓库层成环
            from ..db.repos.metadata import _delete_cascading_children  # 顶层导入会和仓库层成环

            if film := await self.session.get(Metadata, current["id"], populate_existing=True):
                await cascade_delete_metadata(self.session, film)
                await _delete_cascading_children(self.session, [current["id"]])
                await self.session.flush()
        else:
            await delete_row(self.session, table, {c: current[c] for c in pk})
        self.result.restored += 1

    def edited_since(self, table: str, after: Mapping[str, Any], current: Mapping[str, Any]) -> bool:
        edited = [
            c
            for c, v in after.items()
            if c in current and c not in _BOOKKEEPING and c != "id" and not is_hidden(v) and not _same(current[c], v)
        ]
        for column in edited:
            self.result.skipped.append(
                {"table": table, "id": current.get("id"), "column": column, "reason": "之后又改过, 这一行不删"}
            )
        return bool(edited)

    async def remove_many(self, table: str, entries: list[dict[str, Any]]) -> None:
        """同一张表的一批新增行一起撤: 查子表、留前像、删除各按批做, 逐行做时几千个文件要几十秒.
        对不上号的 (编号换了、另一条占着) 逐行走 ``remove``."""
        keys = [(self.ids.get((table, e["after"]["id"]), e["after"]["id"]),) for e in entries]
        found = await find_rows(self.session, table, keys)
        rows: dict[Any, dict[str, Any]] = {}
        for entry, key in zip(entries, keys, strict=True):
            wanted, _ = self.remap(table, entry["after"])
            current = found.get(key)
            if current is None or not ((table, entry["after"]["id"]) in self.ids or _same_row(table, wanted, current)):
                await self.remove(entry)
            elif not self.edited_since(table, entry["after"], current):
                rows[current["id"]] = current
        for child, column in self.blocking(table):
            for held in await select_rows(self.session, child, column, list(rows)):
                if held[column] in rows:
                    reason = f"之后又挂上了新内容 ({child}), 这一行不删"
                    self.result.skipped.append({"table": table, "id": held[column], "column": "id", "reason": reason})
                    del rows[held[column]]
        if not rows:
            return
        await self.recorder.capture_deleted(table, list(rows))
        await delete_rows(self.session, table, list(rows.values()))
        self.result.restored += len(rows)

    def blocking(self, table: str) -> list[tuple[str, str]]:
        """指着 ``table``、有行时删它会报外键错或带走用户内容的子表."""
        out: list[tuple[str, str]] = []
        for child, column in referencing(table):
            declared = {fk.parent.name: str(fk.ondelete).upper() for fk in table_of(child).foreign_keys}
            if declared.get(column) in ("CASCADE", "SET NULL") and child not in _USER_CHILDREN:
                continue
            out.append((child, column))
        return out

    async def children(self, table: str, row_id: int) -> list[str]:
        """还指着这一行、删它会报外键错或带走用户内容的子表."""
        return [c for c, column in self.blocking(table) if await select_rows(self.session, c, column, [row_id])]


def _merge_names(before: Any, after: Any, current: Any) -> list[str] | None:
    """名单的三方合并; 这条记录换上去的名字现在已经不在了就不动 (返回 None)."""
    try:
        old, new, now = (json.loads(v or "[]") for v in (before, after, current))
    except TypeError, ValueError:
        return None
    if not all(isinstance(v, list) for v in (old, new, now)):
        return None
    removed = [x for x in old if x not in new]
    added = [x for x in new if x not in old]
    if not (removed or added) or any(x not in now for x in added):
        return None
    renamed: dict[str, str] = {}
    if len(old) == len(new):
        renamed = {n: o for o, n in zip(old, new, strict=True) if n in added and o in removed}
    merged: list[str] = []
    for name in now:
        put = renamed.get(name, None if name in added else name)
        if put is not None and put not in merged:
            merged.append(put)
    for name in removed:
        if name not in merged:
            earlier = [x for x in old[: old.index(name)] if x in merged]
            merged.insert(merged.index(earlier[-1]) + 1 if earlier else 0, name)
    return merged


def _adoption_as(before: Any, current: Any) -> str:
    """``current`` 里「采用来源」写的项改回 ``before`` 的样子, 别的项不动."""
    old, now = (json.loads(v) if isinstance(v, str) else dict(v or {}) for v in (before, current))
    merged = {k: v for k, v in now.items() if k not in _ADOPTION}
    merged |= {k: old[k] for k in _ADOPTION if k in old}
    return current if merged == now else json.dumps(merged, ensure_ascii=False)


def _paired(entries: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """整组删掉重写的子表 (``_REWRITTEN``) 按唯一键重新配对: 记录里两边都有的是同一行 (编号换了、次序变了), 只改
    那几列; 只在改前的要写回, 只在改后的要撤掉. 按编号配会把别名对错人. 没有 ``after`` 的是半成品留档."""
    out: list[dict[str, Any]] = []
    rows: dict[tuple[str, str], list[Any]] = {}  # (表, 唯一键) -> [改前, 改后, 是否根行, 半成品]
    for entry in entries:
        halfway = "after" not in entry
        entry = {**entry, "after": None, "halfway": True} if halfway else entry
        table = entry["t"]
        if table not in _REWRITTEN:
            out.append(entry)
            continue
        for index, name in enumerate(("before", "after")):
            if (row := entry[name]) is not None:
                key = json.dumps([row[c] for c in unique_keys(table)[0]], ensure_ascii=False)
                slot = rows.setdefault((table, key), [None, None, False, False])
                slot[index] = row
                slot[2] = slot[2] or bool(entry.get("root"))
                slot[3] = slot[3] or halfway
    for (table, _), (before, after, root, halfway) in rows.items():
        if before is not None and after is not None:
            before = {**before, "id": after["id"]}
            if before == after:
                continue
        elif before is not None:  # 旧编号可能已是另一行的现编号: 取负数当占位, 写回时另给新号
            before, root = {**before, "id": -before["id"]}, False
        out.append({"t": table, "before": before, "after": after, "root": root, "halfway": halfway and after is None})
    return out


def _merge_keyed(before: Any, after: Any, current: Any, frozen: set[str]) -> tuple[Any, list[str]] | None:
    """三方合并一个按项记账的列; 返回 ``(写回的值, 没改回的键)``, 不是这种形状返回 None. ``frozen`` 里的字段整项不动."""
    try:
        old, new, now = (json.loads(v) if isinstance(v, str) else v for v in (before, after, current))
    except ValueError:
        return None
    kept: list[str] = []
    if all(isinstance(v, list) for v in (old, new, now)):
        merged: Any = [x for x in now if not (x in new and x not in old) or x in frozen]
        merged += [x for x in old if x not in new and x not in merged and x not in frozen]
        kept = [str(x) for x in {*old, *new} if x in frozen and (x in old) != (x in new) and (x in now) != (x in old)]
    elif all(isinstance(v, dict) for v in (old, new, now)):
        merged = dict(now)
        for key in {*old, *new}:
            if old.get(key) == new.get(key):
                continue
            if str(key).removesuffix(_BASIS_SUFFIX) in frozen or now.get(key) != new.get(key):
                if now.get(key) != old.get(key):
                    kept.append(str(key))
            elif key in old:
                merged[key] = old[key]
            else:
                merged.pop(key, None)
    else:
        return None
    return (current if merged == now else json.dumps(merged, ensure_ascii=False)), sorted(kept)


def _same_row(table: str, saved: Mapping[str, Any], current: Mapping[str, Any]) -> bool:
    """编号会被复用: 有入库时间的按它认; 没有的先核唯一键, 媒体库核路径."""
    created = saved.get("created_at")
    if created is not None and "created_at" in current:
        return _same(created, current["created_at"])
    keys = [k for k in unique_keys(table) if all(saved.get(c) is not None and not is_hidden(saved.get(c)) for c in k)]
    if keys:
        return any(all(_same(saved[c], current.get(c)) for c in k) for k in keys)
    if table == "libraries" and saved.get("path") is not None:
        return _same(saved["path"], current.get("path"))
    return True


def _done_key(table: str, row: Mapping[str, Any]) -> str:
    return json.dumps([table, _ident(table, row)], ensure_ascii=False, default=str)


def _target(table: str, column: str) -> str:
    return dict(references(table)).get(column, "")


def _probe_moves(moved: list[list[str]]) -> tuple[set[str], list[str]]:
    """搬之前看一遍: ``(这次会从回收目录搬回的原路径, 回收目录里已经没有的原路径)``."""
    going: set[str] = set()
    absent: list[str] = []
    for original, stored in moved:
        if not os.path.lexists(stored):
            absent.append(original)
        elif not os.path.lexists(original):
            going.add(original)
    return going, absent


def _replaced(row: Mapping[str, Any], gone: list[Path]) -> str | None:
    """原位是不是另一个文件: 只看回收目录里已经没有原件的, 比大小."""
    path = Path(row["path"])
    size = row.get("size")
    if size is None or not any(path == root or root in path.parents for root in gone):
        return None
    try:
        actual = path.stat().st_size
    except OSError:
        return None
    if actual == size:
        return None
    return "回收目录里的原文件已经不在了, 原位是另一个文件 (大小不同), 记录没有放回"


def _look_at_places(
    rows: list[Mapping[str, Any]], unmoved: dict[str, str], gone: list[Path]
) -> tuple[dict[str, str | None], dict[str, str | None]]:
    absent = {row["path"]: why_absent(row["path"], unmoved) for row in rows}
    replaced = {row["path"]: None if absent[row["path"]] else _replaced(row, gone) for row in rows}
    return absent, replaced


async def return_files(
    read: Callable[[], AbstractAsyncContextManager[AsyncSession]],
    write: Callable[[], AbstractAsyncContextManager[AsyncSession]],
    record_id: int,
) -> ReturnedFiles | None:
    """(fork) ``restore`` 之前调, 不占写锁地把回收目录里的文件搬回原位; 只在记下要搬哪些时开一个短写事务.

    记录没有要搬的文件、或 ``restore`` 不会走到搬文件那一步时返回 None (原因由 ``restore`` 报).
    """
    async with read() as session:
        record = await session.get(UndoRecord, record_id)
        if record is None or record.restored_at is not None or record.blocked_reason:
            return None
        try:
            body = await asyncio.to_thread(read_archive, undo_dir(session), record.file)
        except (FileNotFoundError, ArchiveBroken) as exc:
            raise RestoreBlocked("留档文件坏了或不在了 (可能已按保留期限清掉)") from exc
        except OSError as exc:
            raise RestoreBlocked("留档暂时读不了 (可能被别的程序占着), 过一会儿再试") from exc
        payload = body.get("payload") or {}
        moved, retrash = payload.get("moved") or [], payload.get("retrash") or []
        if not (moved or retrash) or await _guard(session, payload.get("guard", [])):
            return None
        returned = set(json.loads(record.restored_note or "{}").get("returned", []))
        foreign = await _foreign_rows(session, retrash, body["entries"]) if retrash else {}
    if retrash:
        stuck = foreign | await asyncio.to_thread(move_away, [m for m in retrash if m[0] not in foreign])
        sent = [m for m in retrash if m[0] not in stuck]
        return ReturnedFiles(set(), {}, {}, {}, sent=sent, stuck=stuck)
    going, absent = await asyncio.to_thread(_probe_moves, moved)
    if going - returned:  # 先记下要搬哪些再搬: 中途断电后再点, 认得原位的是自己搬回去的
        async with write() as session:
            from ..db.repos.base import acquire_write_lock  # 放在这里: 顶层导入会和仓库层成环

            await acquire_write_lock(session)
            if (record := await session.get(UndoRecord, record_id)) is None:
                return None
            note = json.loads(record.restored_note or "{}")
            record.restored_note = json.dumps({**note, "returned": sorted(returned | going)}, ensure_ascii=False)
            session.add(record)
            await session.commit()
    unmoved = await asyncio.to_thread(move_back, moved)
    rows = [e["before"] for e in body["entries"] if e["t"] == "media_files" and e["before"] is not None]
    gone = [Path(o) for o in absent if o not in returned]
    brought = [m for m in moved if m[0] in (going | returned) and m[0] not in unmoved]
    places = await asyncio.to_thread(_look_at_places, rows, unmoved, gone)
    return ReturnedFiles(going, unmoved, *places, brought=brought)


def _added_file(entry: Mapping[str, Any]) -> bool:
    return entry["t"] == "media_files" and entry["before"] is None and entry["after"] is not None


async def _foreign_rows(
    session: AsyncSession, moves: list[list[str]], entries: list[Mapping[str, Any]]
) -> dict[str, str]:
    """(fork, Q305) 要挪走的路径上 (含目录下面) 登记着不归这次撤销的文件: 这一项不能挪."""
    mine = {(e["after"]["path"], e["after"].get("created_at")) for e in entries if _added_file(e)}
    held: dict[str, str] = {}
    sql = text("SELECT path, created_at FROM media_files WHERE path = :p OR (path >= :low AND path < :high)")
    conn = await session.connection()
    for original, _ in moves:
        bounds = {"p": original, "low": original + os.sep, "high": original + chr(ord(os.sep) + 1)}
        if any((path, created) not in mine for path, created in (await conn.execute(sql, bounds)).all()):
            held[original] = f"这里又登记了别的文件, 没有挪进回收目录: {original}"
    return held


async def _open_archive(session: AsyncSession, record: UndoRecord) -> dict[str, Any]:
    directory = undo_dir(session)
    try:
        return await asyncio.to_thread(read_archive, directory, record.file)
    except (FileNotFoundError, ArchiveBroken) as exc:
        raise RestoreBlocked("留档文件坏了或不在了 (可能已按保留期限清掉)") from exc
    except OSError as exc:
        raise RestoreBlocked("留档暂时读不了 (可能被别的程序占着), 过一会儿再试") from exc


class _Progress:
    """一次放回的进度: 收尾、记下做到哪、按需分批提交."""

    def __init__(
        self,
        restorer: _Restorer,
        record: UndoRecord,
        record_id: int,
        entries: list[dict[str, Any]],
        *,
        chunked: bool,
        keep_marked: bool,
    ) -> None:
        # (fork, Q336) 放回改了演员表要记进第二层; 在函数里导入, 避开 ``undo`` 与仓库层的环
        from ..lineage.restore_trail import CastTrail

        self.restorer = restorer
        self.record = record
        self.entries = entries
        self.chunked = chunked
        self.keep_marked = keep_marked
        self.finished = 0
        self.trail = CastTrail(restorer.session, entries, record_id=record_id, title=record.title)
        self.held = time.monotonic()

    async def note(self) -> str:
        restorer = self.restorer
        values = asdict(restorer.result).items()
        kept = {k: v for k, v in values if k in ("restored", "missing", "skipped", "notes")}
        progress: dict[str, Any] = {"done": restorer.done, "adopted": restorer.adopted}
        if restorer.returned:
            progress["returned"] = sorted(restorer.returned)
        if names := await restorer.aliases_now(self.entries):
            progress |= {"aliases": names, "stale": sorted(restorer.stale_aliases)}
        return json.dumps({**kept, **progress}, ensure_ascii=False, default=str)

    async def finish_part(self) -> None:
        restorer = self.restorer
        await restorer.session.flush()
        await finish_restore(
            restorer.session,
            self.record,
            restorer.result,
            restorer.result.inserted[self.finished :],
            keep_marked=self.keep_marked,
        )
        self.finished = len(restorer.result.inserted)

    async def checkpoint(self) -> None:
        if not self.chunked or time.monotonic() - self.held < HOLD_SECONDS:
            return
        restorer, session, recorder = self.restorer, self.restorer.session, self.restorer.recorder
        await self.finish_part()
        self.record.restored_note = await self.note()
        session.add(self.record)
        await recorder.commit()
        await self.trail.close_part()
        await asyncio.sleep(YIELD_SECONDS)
        from ..db.repos.base import acquire_write_lock  # 放在这里: 顶层导入会和仓库层成环

        await acquire_write_lock(session)
        await session.refresh(self.record)
        if recorder.record.id is not None:
            await session.refresh(recorder.record)
        restorer.current.clear()
        await self.trail.open_part(restorer.ids, restorer.result.inserted)
        self.held = time.monotonic()


def _take_files(restorer: _Restorer, files: ReturnedFiles | None, earlier: Mapping[str, Any]) -> None:
    """(fork) 把 ``return_files`` 搬文件的结果记进这次放回."""
    if files is None:
        raise RestoreBlocked("这条记录刚变过, 再点一次")
    restorer.files = files
    restorer.returned = (set(earlier.get("returned", [])) | files.going) - set(files.unmoved)
    failed = files.unmoved | files.stuck
    restorer.result.missing += [{"table": "files", "id": p, "reason": r} for p, r in failed.items()]
    for key, pairs in (("retrash", files.brought), ("moved", files.sent)):  # (Q305) 这条放回还能撤销
        if pairs:
            restorer.recorder.payload[key] = pairs


async def _put_back(
    restorer: _Restorer, entries: list[dict[str, Any]], checkpoint: Callable[[], Awaitable[None]]
) -> None:
    """删掉的行写回、改过的行改回."""
    deleted = [e for e in entries if e["after"] is None]
    for entry in [e for e in deleted if e["t"] not in _LINK_FK]:
        await restorer.restore_row(entry)
        await checkpoint()
    await restorer.prefetch(entries)
    for entry in entries:
        if entry["after"] is not None and entry["before"] is not None:
            await restorer.revert(entry)
            await checkpoint()
    for entry in [e for e in deleted if e["t"] in _LINK_FK]:  # 名单放回之后才知道哪些关联该放
        await restorer.restore_row(entry)
        await checkpoint()


async def _take_out(
    restorer: _Restorer,
    entries: list[dict[str, Any]],
    files: ReturnedFiles | None,
    checkpoint: Callable[[], Awaitable[None]],
) -> None:
    """当时新增的行删掉."""
    # 片商 / 发行商 / 系列最后撤: 要等当时放回的影片先撤掉, 才看得出还有没有别的片在用
    added = sorted((e for e in reversed(entries) if e["before"] is None), key=lambda e: e["t"] in _SCALARS)
    if files is not None and files.stuck:  # (Q305) 文件还在原位的行留着
        added = [e for e in added if not (_added_file(e) and files.holding(e["after"]["path"]))]
    for table, group in groupby(added, key=lambda e: e["t"]):
        if has_rowid_id(table) and table != "metadata" and table not in _SCALARS and table not in _REWRITTEN:
            for part in batched(group, _REMOVE_BATCH, strict=False):
                await restorer.remove_many(table, list(part))
                await checkpoint()
            continue
        for entry in group:
            await restorer.remove(entry)
            await checkpoint()


async def restore(
    session: AsyncSession,
    record_id: int,
    *,
    chunked: bool = False,
    keep_marked: bool = True,
    files: ReturnedFiles | None = None,  # (fork)
) -> RestoreResult | None:
    """在调用方的写事务里放回并提交; 记录不存在返回 None, 不能恢复抛 ``RestoreBlocked``. 放回过的不重复做.

    ``chunked``: 事务占写锁超过 ``HOLD_SECONDS`` 就带着进度提交一次再接着放 (调用方全程持程序内的写锁, 程序里别的写入
    排队等). 中途出错或断电, 记录停在「没恢复完」, 再点一次接着做.
    (fork) ``keep_marked``: 放回空条目时记下名字、以后不再当空条目清 (用户自己放回的); 程序按规则放回时为假.
    (fork) ``files``: ``return_files`` 的结果; 这里不读写记录里的那些文件.
    """
    record = await session.get(UndoRecord, record_id)
    if record is None:
        return None
    if record.restored_at is not None:
        return RestoreResult(already=True)
    if record.blocked_reason:
        raise RestoreBlocked(record.blocked_reason)
    body = await _open_archive(session, record)
    result = RestoreResult()
    payload = body.get("payload") or {}
    if changed := await _guard(session, payload.get("guard", [])):
        result.skipped = changed
        result.notes.append("这次审核写进去的值之后又改过, 整条没有退回; 审核记录保持原样")
        return result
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
        restorer.idents = {(t, i): known for t, i, known in body.get("idents", [])}
        entries = _ordered(_paired(body["entries"]))
        earlier = json.loads(record.restored_note or "{}")
        await restorer.reload(earlier, entries)  # 上次只放回了一部分
        restorer.stale_aliases = set(earlier.get("stale", []))
        # 上次放回到一半时别名已经改过一些: 和那时留下的样子比, 不和记录写完时比
        await restorer.find_stale_aliases(entries, earlier.get("aliases", payload.get("aliases_after")))
        progress = _Progress(restorer, record, record_id, entries, chunked=chunked, keep_marked=keep_marked)
        if payload.get("moved") or payload.get("retrash"):  # 文件由 ``return_files`` 先搬, 搬成了才动库行
            _take_files(restorer, files, earlier)
        await progress.trail.open_part(restorer.ids, result.inserted)
        for saved in body.get("parents", []):
            await restorer.parent(saved)
        await _put_back(restorer, entries, progress.checkpoint)
        await _take_out(restorer, entries, files, progress.checkpoint)
        await restorer.align_links()
        await restorer.follow_renames()
        if payload and (handler := HANDLERS.get(record.kind)):
            await handler(session, record, payload, result)
        if aliases := await restorer.aliases_now(entries):
            recorder.payload["aliases_after"] = aliases
        await progress.finish_part()
        if restorer.stopped_tasks:
            count = restorer.stopped_tasks
            result.notes.append(f"{count} 个删除时还没跑完的任务按「失败」放回, 需要的话在任务页重试")
        # 只放回一部分: 不算已恢复, 可以再点, 超容量清理也不当它恢复过
        complete = not result.missing and bool(result.restored or restorer.done or not result.skipped)
        if complete or restorer.done or restorer.adopted:
            record.restored_at = datetime.now(UTC) if complete else None
            record.restored_note = await progress.note()
            session.add(record)
        elif "returned" in json.loads(record.restored_note or "{}"):  # 一行都没放回: 只改记下的搬回名单
            record.restored_note = json.dumps({**earlier, "returned": sorted(restorer.returned)}, ensure_ascii=False)
            session.add(record)
        new = await recorder.commit()
        await progress.trail.close_part()
        result.record_id = new.id if new is not None else None
    return result


async def _guard(session: AsyncSession, guard: list[list[Any]]) -> list[dict[str, Any]]:
    """审核记录: 审核行和它写进去的值同进退. ``guard`` = ``[表, 编号, 列, 改后值]``, 返回之后又改过的."""
    changed: list[dict[str, Any]] = []
    for table, row_id, column, after in guard:
        current = await find_row(session, table, {"id": row_id})
        if current is None or not _same(current.get(column), after):
            reason = "这一行已经不在库里" if current is None else "之后又改过, 保留现在的值"
            changed.append({"table": table, "id": row_id, "column": column, "reason": reason})
    return changed
