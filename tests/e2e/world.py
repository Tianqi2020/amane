"""(fork) 全流程验收的假世界: 假小片库、假站点、快照与比对.

走的都是产品自己的入口 (界面接口 + 后台 worker); 只有两处替身: 站点爬虫与网络请求 / 图片下载.
整理只由本人发起 (D-01): 夹具客户端带界面凭据 (``tests/api/conftest.py::ui_headers``), 不改 ``held_types`` 与 ``human_only``.
"""

from __future__ import annotations

import contextlib
import json
import sqlite3
from pathlib import Path
from typing import TYPE_CHECKING, Any

from PIL import Image

from amane.crawlers.factory import CrawlerFactory
from amane.crawlers.models import MediaMetadata
from amane.db.models import TaskStatus
from amane.downloads.service import DownloadService
from amane.net.errors import FailureKind, RequestError, RequestFailure
from amane.net.http import WebClient
from tests.helpers import await_for, tree_snapshot

if TYPE_CHECKING:
    from collections.abc import Iterable

    import pytest
    from fastapi import FastAPI
    from httpx2 import AsyncClient

    from amane.db.repository import Repository

STUDIO = "テスト片商"
ACTOR = "高橋しょう子"
CONFLICT = "CCC-003"
"""两个来源认成了两部片的番号: 刮削后进身份待审."""

LEDGER_TABLES = frozenset({"tasks", "task_groups", "task_links", "task_id_counter", "undo_records", "operation_log"})
"""撤销账本与任务 / 操作日志本身的行, 撤销后照样留着 (RC1 H-05 口径)."""
_IGNORED_COLUMNS = frozenset({"id", "operator", "updated_by", "task_id", "group_id", "lineage_judgment_id"})
"""行号 (含指向第二层只追加历史的指针)、任务号与审计列."""
_RECORD_KEYS = frozenset({"history", "local", "at", "task_id"})
"""JSON 里的记录键: meta 的 history / local, 只记时间的 at, 任务号."""
_KEPT_DIRS = (".amane_trash", ".amane_undo")
DRAIN_TIMEOUT = 180.0
"""新库启动时先排一批一次性整理任务 (含整库备份), CI 上要二三十秒."""


def film(number: str, **overrides: Any) -> MediaMetadata:
    base = {
        "number": number,
        "title": f"テスト作品 {number} の長い題名です",
        "release": "2022-01-04",
        "runtime": 120,
        "actors": [ACTOR],
        "studio": STUDIO,
        "thumb_urls": [f"https://img.test/{number}-thumb.jpg"],
        "poster_urls": [f"https://img.test/{number}-poster.jpg"],
    }
    return MediaMetadata.model_validate({**base, **overrides})


class _Site:
    def __init__(self, name: str) -> None:
        self.name = name

    async def fetch(self, query: Any, options: Any = None) -> MediaMetadata | None:
        if self.name == "javbus" and query.number == CONFLICT:
            return film(
                CONFLICT,
                title="まったく別のビアンたちの愛情物語",
                release="2010-02-18",
                runtime=89,
                actors=["星空ありす", "優美あい"],
            )
        return film(query.number)


def _fake_network(monkeypatch: pytest.MonkeyPatch) -> None:
    """换掉类上的方法: 改设置会重建爬虫工厂与网络客户端, 换实例会失效."""
    sites = {name: _Site(name) for name in ("javdb", "javbus")}

    async def get(_self: object, name: str) -> _Site | None:
        return sites.get(str(name))

    async def get_actor(_self: object, name: str) -> None:
        return None

    async def download(_self: object, url: str, dest: Path, **_: object) -> bool:
        Path(dest).parent.mkdir(parents=True, exist_ok=True)
        size = (379, 538) if url.endswith("poster.jpg") else (800, 538)
        Image.new("RGB", size, "blue").save(dest, "JPEG")
        return True

    async def request(_self: object, url: str, *_: object, **__: object) -> None:
        raise RequestError(str(url), RequestFailure(kind=FailureKind.CURL, message="test stub"))

    monkeypatch.setattr(CrawlerFactory, "get", get)
    monkeypatch.setattr(CrawlerFactory, "get_actor", get_actor)
    monkeypatch.setattr(WebClient, "download", download)
    monkeypatch.setattr(WebClient, "request", request)


def video_bytes(tag: str) -> bytes:
    """几 KB 的假视频, 每个标记内容不同."""
    return (tag.encode() + b"\x00") * 512


class World:
    """源库 (下载落地的地方, 整理去向是目标库) + 目标库, 都在 ``tmp_path/files`` 下."""

    def __init__(self, client: AsyncClient, app: FastAPI, repo: Repository, tmp_path: Path) -> None:
        self.client, self.app, self.repo, self.tmp = client, app, repo, tmp_path
        self.files = tmp_path / "files"
        self.src = self.files / "src"
        self.dst = self.files / "dst"
        self.upload = self.files / "upload"
        self.src_id = self.dst_id = 0

    async def build(self, monkeypatch: pytest.MonkeyPatch) -> None:
        _fake_network(monkeypatch)
        for folder in (self.src, self.dst, self.upload):
            folder.mkdir(parents=True, exist_ok=True)
        self.dst_id = await self._library("目标库", self.dst)
        self.src_id = await self._library("下载库", self.src, organize_target_id=self.dst_id)
        await self.drain()  # 启动与建库排的任务先跑完, 之后的快照不掺它们

    async def _library(self, name: str, path: Path, **extra: Any) -> int:
        body = {"name": name, "path": str(path), "automation": "none", "scan": False, **extra}
        response = await self.client.post("libraries", json=body)
        assert response.status_code == 201, response.text
        return response.json()["id"]

    def put(self, relative: str, tag: str | None = None) -> Path:
        path = self.files / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(video_bytes(tag or relative))
        return path

    async def drain(self) -> None:
        async def idle() -> bool:
            tasks = await self.repo.list_tasks(statuses=(TaskStatus.QUEUED, TaskStatus.RUNNING), limit=1)
            return not tasks

        await await_for(idle, timeout=DRAIN_TIMEOUT)

    async def run(self, submission: dict[str, Any]) -> Any:
        """经界面接口提交一个任务, 等队列空, 返回它 (须成功)."""
        response = await self.client.post("tasks", json=submission)
        assert response.status_code == 202, response.text
        await self.drain()
        task = await self.repo.get_task(response.json()["id"])
        assert task is not None and task.status == TaskStatus.DONE, (task and task.error, submission)
        return task

    async def scan(self, library_id: int) -> None:
        """扫描入库并刮削待刮的文件."""
        await self.run({"type": "refresh", "library_id": library_id})

    async def organize(self) -> Any:
        return await self.run({"type": "organize", "library_id": self.src_id})

    async def download(self, *numbers: str) -> None:
        """加入下载 → 文件落进源库 → 扫描刮削 → 下载列表对账."""
        response = await self.client.post("downloads", json={"numbers": list(numbers)})
        assert response.status_code == 202, response.text
        for number in numbers:
            self.put(f"src/{number}.mp4")
        await self.scan(self.src_id)
        await DownloadService(self.repo, lambda: self.app.state.runtime.config.hot.forum).reconcile()

    async def media(self, relative: str) -> Any:
        return await self.repo.get_media_file_by_path(str(self.files / relative))

    async def json(self, url: str, **params: Any) -> Any:
        response = await self.client.get(url, params=params)
        assert response.status_code == 200, response.text
        return response.json()

    async def post(self, url: str, body: Any = None, *, status: int = 200) -> Any:
        response = await self.client.post(url, json=body)
        assert response.status_code == status, (url, response.status_code, response.text)
        return response.json() if response.content else None

    # --- 快照 ---

    def tree(self) -> dict[str, dict[str, str]]:
        """``files/`` 下的目录、文件哈希、链接; 不含回收目录、撤销存放处与给人看的整理记录 (撤销按设计不删)."""
        snapshot = tree_snapshot(self.files)

        def kept(relative: str) -> bool:
            parts = relative.split("/")
            return not any(p in _KEPT_DIRS for p in parts) and not parts[-1].startswith("_amane整理")

        return {kind: {k: v for k, v in entries.items() if kept(k)} for kind, entries in snapshot.items()}

    def tables(self, only: Iterable[str] | None = None) -> dict[str, list[str]]:
        """主库相关表的全部行, 按 H-05 口径归一: 去掉账本表、行号、任务号与审计列, 时间列只留「有没有」,
        JSON 列按键排序并去掉 history / local 记录键, ``*media_file_id`` 换成该文件的路径."""
        db = sqlite3.connect(self.tmp / "data" / "amane.db")
        db.row_factory = sqlite3.Row
        try:
            paths = {row["id"]: row["path"] for row in db.execute("SELECT id, path FROM media_files")}
            names = [
                row["name"]
                for row in db.execute("SELECT name, sql FROM sqlite_master WHERE type = 'table'")
                if not row["name"].startswith("sqlite_")
                and "VIRTUAL" not in (row["sql"] or "")
                and "_fts" not in row["name"]
            ]
            wanted = set(only) if only is not None else set(names) - LEDGER_TABLES
            result: dict[str, list[str]] = {}
            for name in sorted(wanted & set(names)):
                rows = [_normalized(dict(row), paths) for row in db.execute(f'SELECT * FROM "{name}"')]
                result[name] = sorted(json.dumps(r, ensure_ascii=False, sort_keys=True, default=str) for r in rows)
            return result
        finally:
            db.close()


def _strip(value: Any) -> Any:
    if isinstance(value, dict):
        return {k: _strip(v) for k, v in value.items() if k not in _RECORD_KEYS and not k.endswith("_at")}
    if isinstance(value, list):
        return [_strip(v) for v in value]
    return value


def _normalized(row: dict[str, Any], paths: dict[int, str]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for column, value in row.items():
        if column in _IGNORED_COLUMNS:
            continue
        if column.endswith("media_file_id"):
            value = paths.get(value, value)
        elif column.endswith("_at"):
            value = value is not None
        elif isinstance(value, str) and value[:1] in "[{":
            with contextlib.suppress(ValueError):
                value = _strip(json.loads(value))
        elif isinstance(value, bytes):
            value = value.hex()
        result[column] = value
    return result


def changed_tables(before: dict[str, list[str]], after: dict[str, list[str]]) -> dict[str, Any]:
    """两份 ``tables()`` 快照的差异, 相同则为空: 一表一行换一行的只列不同的字段, 否则列只在前 / 只在后的行."""
    result: dict[str, Any] = {}
    for name in sorted(set(before) | set(after)):
        old, new = before.get(name, []), after.get(name, [])
        if old == new:
            continue
        lost, extra = [r for r in old if r not in new], [r for r in new if r not in old]
        if len(lost) == len(extra) == 1:
            result[name] = _leaves(json.loads(lost[0]), json.loads(extra[0]))
        else:
            result[name] = {"lost": lost, "extra": extra}
    return result


def _leaves(old: Any, new: Any, at: str = "") -> dict[str, tuple[Any, Any]]:
    if isinstance(old, dict) and isinstance(new, dict):
        found: dict[str, tuple[Any, Any]] = {}
        for key in sorted(set(old) | set(new)):
            found.update(_leaves(old.get(key), new.get(key), f"{at}.{key}" if at else key))
        return found
    return {} if old == new else {at: (old, new)}


BBB_IN_STOCK = f"dst/{STUDIO}/BBB-002/BBB-002.mp4"
"""目标库里早就有的那一份 BBB-002."""


def organized(number: str) -> str:
    """默认视频模板 ``{studio}/{number}/{number}.{ext}`` 下在目标库里的位置."""
    return f"dst/{STUDIO}/{number}/{number}.mp4"


async def arrive(world: World) -> None:
    """通用开场: 目标库已有 BBB-002; 下载 AAA-001 (正常)、BBB-002 (同名)、CCC-003 (身份存疑) 落进源库并刮削."""
    world.put(BBB_IN_STOCK, "old-bbb")
    await world.scan(world.dst_id)
    await world.download("AAA-001", "BBB-002", CONFLICT)


async def pending(world: World, url: str) -> dict[str, Any]:
    """审核列表里唯一的那条待处理."""
    items = (await world.json(url, status="pending"))["items"]
    assert len(items) == 1, items
    return items[0]


def lineage_rows(world: World, number: str) -> list[dict[str, Any]]:
    """第二层身份判定的全部行 (含被取代的历史)."""
    db = sqlite3.connect(world.tmp / "data" / "lineage.db")
    db.row_factory = sqlite3.Row
    try:
        rows = db.execute("SELECT * FROM identity_judgments WHERE number = ? ORDER BY id", (number,))
        return [dict(row) for row in rows]
    finally:
        db.close()
