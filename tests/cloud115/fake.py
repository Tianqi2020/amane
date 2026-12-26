"""内存里的假 115 网盘: 行为按真接口实测与文档写 (同名文件移动时直接覆盖、删除进回收站、不存在的目录列不出).

测试用它跑盘点、整理与撤销, 并核对网盘的最终状态.
"""

from __future__ import annotations

import itertools
from dataclasses import dataclass, field
from datetime import UTC, datetime

from amane.cloud115.api import (
    ROOT_ID,
    Account,
    Cloud115Error,
    Entry,
    Page,
    RecycledEntry,
    Rejected,
)
from amane.db.repos.cloud115 import FileRow


@dataclass
class Node:
    id: str
    parent_id: str
    name: str
    is_dir: bool
    size: int = 0
    sha1: str | None = None
    pick_code: str | None = None
    created_at: datetime | None = None


@dataclass
class FakeCloud115:
    nodes: dict[str, Node] = field(default_factory=dict)
    recycle: list[tuple[str, Node, list[Node]]] = field(default_factory=list)
    """(回收站 id, 被删的项, 连带删掉的下级)."""
    calls: list[str] = field(default_factory=list)
    fail: dict[str, Cloud115Error] = field(default_factory=dict)
    """方法名 → 下一次调用时抛的错误 (抛一次就移除)."""
    fail_always: dict[str, Cloud115Error] = field(default_factory=dict)
    unanswered: dict[str, Cloud115Error] = field(default_factory=dict)
    """方法名 → 下一次做完以后抛的错误: 改动已经生效."""
    deleted_at: dict[str, datetime] = field(default_factory=dict)
    """回收站 id → 删除时刻."""
    overwritten: list[str] = field(default_factory=list)
    """被同名移动覆盖掉 (找不回) 的文件 id; 整理永远不该让它非空."""
    closed: bool = False
    space: tuple[int, int] | None = None
    """(总空间, 已用) 字节; 空 = 115 没给."""
    _ids: itertools.count[int] = field(default_factory=lambda: itertools.count(1000))

    # --- 搭建 ---

    def add(self, path: str, *, size: int = 0, sha1: str | None = None, node_id: str | None = None) -> str:
        """按路径建文件 (``size``/``sha1``) 或目录 (路径以 ``/`` 结尾), 缺的上级目录自动建. 返回 id."""
        is_dir = path.endswith("/")
        parts = [part for part in path.split("/") if part]
        parent = ROOT_ID
        for name in parts[:-1]:
            parent = self._child_dir(parent, name)
        if is_dir:
            return self._child_dir(parent, parts[-1], node_id=node_id)
        new_id = node_id or str(next(self._ids))
        self.nodes[new_id] = Node(new_id, parent, parts[-1], False, size, sha1)
        return new_id

    def _child_dir(self, parent: str, name: str, *, node_id: str | None = None) -> str:
        for node in self.nodes.values():
            if node.parent_id == parent and node.name == name and node.is_dir:
                return node.id
        new_id = node_id or str(next(self._ids))
        self.nodes[new_id] = Node(new_id, parent, name, True)
        return new_id

    def path_of(self, node_id: str) -> str:
        parts: list[str] = []
        current = node_id
        while current != ROOT_ID:
            node = self.nodes[current]
            parts.append(node.name)
            current = node.parent_id
        return "/" + "/".join(reversed(parts))

    def tree(self) -> dict[str, tuple[int, str | None]]:
        """所有文件: 路径 → (大小, sha1)."""
        return {self.path_of(n.id): (n.size, n.sha1) for n in self.nodes.values() if not n.is_dir}

    def dirs(self) -> set[str]:
        return {self.path_of(n.id) for n in self.nodes.values() if n.is_dir}

    def _answer(self, method: str) -> None:
        """做完了才出错: 115 做了, 应答没回来."""
        if method in self.unanswered:
            raise self.unanswered.pop(method)

    def _check(self, method: str) -> None:
        self.calls.append(method)
        if method in self.fail_always:
            raise self.fail_always[method]
        if method in self.fail:
            raise self.fail.pop(method)

    def _children(self, dir_id: str) -> list[Node]:
        return [n for n in self.nodes.values() if n.parent_id == dir_id and n.id != ROOT_ID]

    def trail(self, dir_id: str) -> tuple[tuple[str, str], ...]:
        chain: list[tuple[str, str]] = []
        current = dir_id
        while current != ROOT_ID:
            node = self.nodes[current]
            chain.append((current, node.name))
            current = node.parent_id
        return tuple(reversed(chain))

    def _entry(self, node: Node) -> Entry:
        return Entry(
            created_at=node.created_at,
            id=node.id,
            parent_id=node.parent_id,
            name=node.name,
            is_dir=node.is_dir,
            size=node.size,
            sha1=node.sha1,
            pick_code=node.pick_code,
        )

    # --- 接口 ---

    async def account(self) -> Account:
        self._check("account")
        total, used = self.space or (None, None)
        return Account(user_id="1", user_name="tester", space_total=total, space_used=used)

    async def list_page(self, dir_id: str, offset: int, limit: int) -> Page:
        self._check("list_page")
        if dir_id != ROOT_ID and (dir_id not in self.nodes or not self.nodes[dir_id].is_dir):
            raise Rejected("115 上没有这个目录")
        children = sorted(self._children(dir_id), key=lambda n: n.id)
        entries = [self._entry(n) for n in children[offset : offset + limit]]
        return Page(entries=entries, total=len(children), trail=self.trail(dir_id))

    async def mkdir(self, parent_id: str, name: str) -> str:
        self._check("mkdir")
        if any(n.name == name for n in self._children(parent_id)):
            raise Rejected("目录已存在", code=20004)
        new_id = str(next(self._ids))
        self.nodes[new_id] = Node(new_id, parent_id, name, True)
        self._answer("mkdir")
        return new_id

    async def move(self, file_id: str, to_dir_id: str) -> None:
        self._check("move")
        node = self.nodes.get(file_id)
        if node is None or (to_dir_id != ROOT_ID and to_dir_id not in self.nodes):
            raise Rejected("文件或目标目录不存在")
        for other in self._children(to_dir_id):
            if other.name == node.name and other.id != file_id:
                # 115 的默认行为: 同名文件直接覆盖 (不进回收站).
                self.overwritten.append(other.id)
                del self.nodes[other.id]
        node.parent_id = to_dir_id
        self._answer("move")

    async def copy(self, file_id: str, to_dir_id: str) -> None:
        self._check("copy")
        node = self.nodes.get(file_id)
        if node is None or node.is_dir or (to_dir_id != ROOT_ID and to_dir_id not in self.nodes):
            raise Rejected("文件或目标目录不存在")
        stem, dot, suffix = node.name.rpartition(".")
        stem, suffix = (stem, suffix.lower()) if stem else (node.name, "")
        dot = dot if suffix else ""
        taken = {other.name for other in self._children(to_dir_id)}
        name = f"{stem}{dot}{suffix}"
        order = 0
        while name in taken:
            order += 1
            name = f"{stem}({order}){dot}{suffix}"
        new_id = str(next(self._ids))
        self.nodes[new_id] = Node(new_id, to_dir_id, name, False, node.size, node.sha1, created_at=datetime.now(UTC))
        self._answer("copy")

    async def rename(self, file_id: str, name: str) -> None:
        self._check("rename")
        node = self.nodes.get(file_id)
        if node is None:
            raise Rejected("文件不存在")
        node.name = name
        self._answer("rename")

    def _subtree(self, node_id: str) -> list[Node]:
        out: list[Node] = []
        for child in self._children(node_id):
            out.append(child)
            if child.is_dir:
                out.extend(self._subtree(child.id))
        return out

    async def delete(self, file_id: str) -> None:
        self._check("delete")
        node = self.nodes.get(file_id)
        if node is None:
            raise Rejected("文件不存在")
        below = self._subtree(file_id) if node.is_dir else []
        for item in [node, *below]:
            del self.nodes[item.id]
        self.recycle.insert(0, (f"rb{file_id}", node, below))
        self.deleted_at[f"rb{file_id}"] = datetime.now(UTC)
        self._answer("delete")

    async def recycled(self, offset: int, limit: int) -> list[RecycledEntry]:
        self._check("recycled")
        return [
            RecycledEntry(  # 115 实测不给原文件 id
                recycle_id=rid,
                file_id=None,
                name=node.name,
                size=node.size,
                parent_id=node.parent_id,
                deleted_at=self.deleted_at.get(rid),
            )
            for rid, node, _ in self.recycle[offset : offset + limit]
        ]

    async def restore(self, recycle_id: str) -> None:
        self._check("restore")
        for index, (rid, node, below) in enumerate(self.recycle):
            if rid == recycle_id:
                if node.parent_id != ROOT_ID and node.parent_id not in self.nodes:
                    raise Rejected("原位置不存在")
                for item in [node, *below]:
                    self.nodes[item.id] = item
                del self.recycle[index]
                return
        raise Rejected("回收站里没有")

    async def close(self) -> None:
        self.closed = True


def file_row(file_id: str, path: str, **changes: object) -> FileRow:
    """索引里的一行; 没写的字段取视频文件的默认值."""
    values: dict[str, object] = {
        "id": file_id,
        "parent_id": "p",
        "is_dir": False,
        "name": path.rsplit("/", 1)[-1],
        "path": path,
        "size": 1,
        "category": "video",
        "number": "ABC-001",
        "number_from": "name",
        "match_key": "abc001",
        "hold": False,
        "excluded": False,
    }
    empty = ("sha1", "pick_code", "duration_s", "definition", "uploaded_at", "cd", "manual_number")
    return FileRow(**{**dict.fromkeys(empty), **values, **changes})  # type: ignore[arg-type]
