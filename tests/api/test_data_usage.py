"""/data-usage: 占用统计与按条目清除."""

from __future__ import annotations

import asyncio
import errno
import io
import logging
import os
import shutil
import sqlite3
import sys
import threading
import time
from contextlib import closing
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from itertools import count
from logging.handlers import RotatingFileHandler
from pathlib import Path
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any, cast
from unittest.mock import AsyncMock

import numpy as np
import pytest
import pytest_asyncio
from PIL import Image

from amane.app.alerts import CODE_TRASH_CLEAR_STUCK
from amane.app.data_usage import clear as clear_module
from amane.app.data_usage import clear_data_usage, scan_data_usage
from amane.app.data_usage.fs import child_usage, remove_entry, walk_usage
from amane.app.data_usage.models import DataSnapshot, DataUsageType, TrashSeenEntry
from amane.app.data_usage.scope import data_dir_groups
from amane.app.runtime import AppRuntime
from amane.app.trash_janitor import TrashJanitor
from amane.db import backup_retention, backup_trash
from amane.db.backup_retention import get_cleanup_runner
from amane.db.backup_state import State
from amane.db.embeddings import EmbeddingKind, EmbeddingWrite
from amane.db.models import TaskType
from amane.enums import Language, MetadataField
from amane.handlers.file import collect_live_resource_refs
from amane.handlers.models import CleanupPayload
from amane.library.delete import DeleteOutcome, delete_target
from amane.library.journal import get_journal
from amane.library.rules import TRASH_DIRNAME, UNDO_DIRNAME
from amane.media import ResourceStore
from amane.net.http import WebClient
from amane.observability import log_retention, shared_config
from amane.sources import runtime as sources_runtime
from amane.utils.settle import write_in_thread
from tests.helpers import make_junction, requires_symlink

if TYPE_CHECKING:
    from collections.abc import Callable

    from fastapi import FastAPI
    from httpx2 import AsyncClient, Response

    from amane.db.repository import Repository
    from amane.library.journal import ChangeJournal


def _jpeg(size: int) -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", (8, 8), "red").save(buf, "JPEG")
    return buf.getvalue().ljust(size, b"\0")


def _mp4(size: int) -> bytes:
    return (b"\x00\x00\x00\x18ftypmp42\x00\x00\x00\x00mp42isom").ljust(size, b"\0")


IMAGE_URL = "https://img.example/poster.jpg"
TRAILER_URL = "https://img.example/trailer.mp4"
STALE_URL = "https://img.example/stale.jpg"

DERIVED = _jpeg(150)
PAYLOADS = {IMAGE_URL: _jpeg(300), TRAILER_URL: _mp4(5000), STALE_URL: _jpeg(70)}


def _stub_client() -> WebClient:
    """只写入预置字节的下载客户端, 资源经 ``ResourceStore.acquire`` 正常落盘与登记."""

    async def download(url: str, dest: Path, **_kwargs: object) -> bool:
        dest.write_bytes(PAYLOADS[url])
        return True

    return AsyncMock(spec=WebClient, download=download)


OLD_BACKUP = "amane.db.pre-migrate-0.1-20260101T000000Z.bak"
NEW_BACKUP = "amane.db.pre-migrate-0.2-20260102T000000Z.bak"


OLD_SIZE, NEW_SIZE = 8 << 20, 9 << 20
SMALL_SIZE = 7 << 20


@pytest.fixture(autouse=True)
def _no_birth_time(monkeypatch: pytest.MonkeyPatch) -> None:
    """测试里造的旧备份文件都是刚建的, 按创建时间会全被当成刚做的."""
    monkeypatch.setattr(backup_retention, "_birth_seconds", lambda _st: None)
    monkeypatch.setattr(backup_trash, "free_bytes", lambda _folder: None)  # 不看跑测试的机器还剩多少空间


def _backup(path: Path, size: int) -> None:
    """数据目录里正在用的 amane.db 的备份 (能通过核对), 补到指定大小; 修改时间调到很久以前."""
    path.parent.mkdir(parents=True, exist_ok=True)
    live = path
    while not (live / "amane.db").is_file():
        live = live.parent
    with closing(sqlite3.connect(live / "amane.db")) as source, closing(sqlite3.connect(path)) as conn:
        source.backup(conn)
    assert path.stat().st_size <= size
    with path.open("ab") as handle:
        handle.write(b"\0" * (size - path.stat().st_size))
    os.utime(path, (1_767_225_600, 1_767_225_600))


@dataclass
class World:
    data_dir: Path
    log_dir: Path
    running_task_id: int
    queued_task_id: int
    done_task_id: int


def _write(path: Path, size: int) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"x" * size)
    return path


@pytest_asyncio.fixture
async def world(
    app: FastAPI, client: AsyncClient, tmp_path: Path, stop_worker: None, monkeypatch: pytest.MonkeyPatch
) -> World:
    runtime: AppRuntime = app.state.runtime
    # 下面把 sources.db / raw-pages.db 写成固定大小的假文件: 取图时第一层的旁路记录不能去打开它们 (打开会改写旁路文件)
    monkeypatch.setattr(sources_runtime, "_store", None)
    data_dir = tmp_path / "data"
    log_dir = tmp_path / "logs"

    # 数据目录里各类文件.
    _write(data_dir / "gfriends.json", 40)
    _write(data_dir / "gfriends.etag", 2)
    _write(data_dir / "tools" / "realesrgan" / "bin.exe", 4000)
    _write(data_dir / "resources-sr" / "ab" / "poster.jpg", 1234)
    _write(data_dir / "series-catalog" / "ABC-001" / "cover.jpg", 500)
    _write(data_dir / "series-catalog" / "ABC-001" / "info.json", 50)
    _write(data_dir / "models" / "m" / "v1" / "vision.onnx", 6000)
    _write(data_dir / "plugins" / "p" / "main.py", 30)
    _write(data_dir / "watermarks" / "x.png", 20)
    _write(data_dir / "stray.txt", 5)
    _write(data_dir / "archive" / "raw-snapshots-202612.jsonl", 90)
    _write(data_dir / "archive" / "raw-snapshots-202611.jsonl", 10)
    _write(data_dir / "raw-pages.db", 300)
    _write(data_dir / "raw-pages.db-wal", 20)
    _write(data_dir / "sources.db", 150)
    _write(data_dir / "sources.db-wal", 10)

    # 日志目录: 当前日志 + 轮转备份 + 三个任务目录.
    # (fork) 先让程序自己不再写这个目录: 清除动作本身与忙机器上的警告都会写进 app.log, 字节数就对不上了.
    # 文件处理器套在 ``log_queue`` 的排队处理器后面 (``target``), 写盘在另一个线程, 所以停掉它的 ``emit``.
    for logger in (logging.getLogger("amane"), logging.getLogger("amane.request")):
        for handler in logger.handlers:
            target = getattr(handler, "target", handler)
            if isinstance(target, RotatingFileHandler) and Path(target.baseFilename).parent == log_dir:
                monkeypatch.setattr(target, "emit", lambda _record: None)
    _write(log_dir / "app.log", 700)
    _write(log_dir / "app.log.1", 300)
    _write(log_dir / "request.log", 50)
    _write(log_dir / "request.log.2", 60)

    repo = runtime.repo
    done = await repo.create_task(TaskType.CLEANUP, CleanupPayload())
    running = await repo.create_task(TaskType.CLEANUP, CleanupPayload())
    queued = await repo.create_task(TaskType.CLEANUP, CleanupPayload())
    assert done.id is not None and running.id is not None and queued.id is not None
    # claim 按创建顺序认领: done 先认领并完成, running 保持执行中, queued 留在队列.
    first = await repo.claim_next_task()
    assert first is not None and first.id == done.id
    assert await repo.complete_task(done.id)
    second = await repo.claim_next_task()
    assert second is not None and second.id == running.id
    for task_id, size in ((done.id, 800), (running.id, 400), (queued.id, 200)):
        _write(log_dir / "tasks" / f"task-{task_id}" / "task.log", size)

    # 资源: 被引用的图片 / 预告片 (外部 URL)、被内部 URL 引用的派生图、未被引用的图、盘上没有记录的残留.
    store = runtime.resource_store
    client_stub = _stub_client()
    for url in PAYLOADS:
        assert await store.acquire(url, client_stub) is not None

    async def producer(dest: Path) -> bool:
        dest.write_bytes(DERIVED)
        return True

    derived = await store.acquire_derived("https://img.example/src.jpg", "crop", "0.7", producer)
    assert derived is not None
    await repo.upsert_metadata(
        "ABC-001",
        poster_urls=[IMAGE_URL],
        thumb_urls=[f"/api/resources/{ResourceStore.url_hash(derived.url)}"],
        trailer_urls=[TRAILER_URL],
    )
    _write(data_dir / "resources" / "zz" / "orphan.bin", 77)
    # 备份放最后做: 行数要和正在用的库对得上
    _backup(data_dir / OLD_BACKUP, OLD_SIZE)
    _backup(data_dir / NEW_BACKUP, NEW_SIZE)
    return World(data_dir, log_dir, running.id, queued.id, done.id)


async def _wait_cleanup() -> None:
    runner = get_cleanup_runner()
    assert runner is not None
    assert await asyncio.to_thread(runner.wait, 60)


@pytest.fixture(autouse=True)
def _cleanup_on(app: FastAPI, client: AsyncClient, monkeypatch: pytest.MonkeyPatch) -> None:
    """备份清理默认关着; 这里的用例显式打开."""
    monkeypatch.setattr(app.state.runtime.config.hot.backup, "auto_cleanup", True)


def _by_key(body: dict) -> dict[str, dict]:
    return {item["key"]: item for item in body["items"]}


@pytest.mark.asyncio(loop_scope="function")
async def test_scan_classifies_sizes_and_levels(client: AsyncClient, world: World) -> None:
    body = (await client.get("data-usage")).json()
    items = _by_key(body)

    expected = {
        "data_dir/database_backup": (OLD_SIZE + NEW_SIZE, 2, "safe"),
        "data_dir/gfriends_index": (42, 2, "redownload"),
        "data_dir/sr_tools": (4000, 1, "redownload"),
        "data_dir/sr_posters": (1234, 1, "redownload"),
        # 系列补全页的图: 已下架的下不回来, 按「可能找不回」.
        "data_dir/series_catalog_cache": (550, 2, "lossy"),
        "data_dir/semantic_models": (6000, 1, "redownload"),
        "data_dir/plugins": (30, 1, "protected"),
        "data_dir/watermarks": (20, 1, "protected"),
        # 快照归档与改前改后记录: 列出占用, 但不提供清空.
        "data_dir/archive": (100, 2, "protected"),
        # 详情页原文库 (含 WAL 旁路文件): 显示大小, 受保护.
        "data_dir/raw_pages": (320, 2, "protected"),
        # 来源库 (第一层观测, 含 WAL 旁路文件): 同样显示大小、受保护.
        "data_dir/sources": (160, 2, "protected"),
        "log_dir/app_logs": (1110, 4, "safe"),
        # 执行中与排队中的任务日志不计入, 只剩已完成的那个.
        "log_dir/task_logs": (800, 1, "safe"),
    }
    for key, (size, files, level) in expected.items():
        assert (items[key]["size_bytes"], items[key]["file_count"], items[key]["level"]) == (size, files, level), key
    # 其他数据: 夹具里的 5 字节文件, 加上第二层 lineage.db (只追加、不可清; 建库夹具写条目时由写库守卫记下, 大小与文件数随之变).
    other = items["data_dir/other_data"]
    assert other["level"] == "protected" and other["size_bytes"] >= 5 and other["file_count"] >= 1
    assert items["data_dir/database"]["level"] == "protected"
    assert items["data_dir/database"]["clearable"] is False
    assert items["data_dir/database_backup"]["clearable"] is True
    assert items["data_dir/sr_tools"]["needs_idle_worker"] is True
    assert items["data_dir/sr_posters"]["needs_idle_worker"] is True
    assert items["data_dir/series_catalog_cache"]["needs_idle_worker"] is True
    assert items["data_dir/series_catalog_cache"]["clearable"] is True
    assert items["data_dir/gfriends_index"]["needs_idle_worker"] is False
    assert body["libraries_included"] is False
    assert not [k for k in items if k.startswith("library:")]
    locations = {loc["location"]: loc for loc in body["locations"]}
    assert set(locations) == {"data_dir", "log_dir"}
    assert locations["log_dir"]["total_bytes"] == 1110 + 800
    assert isinstance(locations["data_dir"]["free_bytes"], int)


@pytest.mark.asyncio(loop_scope="function")
async def test_archive_is_protected_and_cannot_be_cleared(client: AsyncClient, world: World) -> None:
    items = _by_key((await client.get("data-usage")).json())
    assert items["data_dir/archive"]["clearable"] is False
    response = await client.post("data-usage/clear", json={"keys": ["data_dir/archive"], "confirm_lossy": True})
    assert response.status_code >= 400
    assert (world.data_dir / "archive" / "raw-snapshots-202612.jsonl").exists()


@pytest.mark.asyncio(loop_scope="function")
async def test_raw_pages_is_protected_and_cannot_be_cleared(client: AsyncClient, world: World) -> None:
    items = _by_key((await client.get("data-usage")).json())
    assert items["data_dir/raw_pages"]["clearable"] is False
    assert items["data_dir/other_data"]["path"].endswith("stray.txt")  # 不再混进「其他数据」
    response = await client.post(
        "data-usage/clear", json={"keys": ["data_dir/raw_pages", "data_dir/database_backup"], "confirm_lossy": True}
    )
    assert response.status_code >= 400
    assert (world.data_dir / "raw-pages.db").exists()
    # 整批先校验: 受保护的拒绝时, 同批里可清的也没有动.
    assert len(list(world.data_dir.glob("amane.db.pre-migrate-*.bak"))) == 2


@pytest.mark.asyncio(loop_scope="function")
async def test_sources_is_protected_and_cannot_be_cleared(client: AsyncClient, world: World) -> None:
    items = _by_key((await client.get("data-usage")).json())
    assert items["data_dir/sources"]["clearable"] is False
    response = await client.post("data-usage/clear", json={"keys": ["data_dir/sources"], "confirm_lossy": True})
    assert response.status_code >= 400
    assert (world.data_dir / "sources.db").exists()


def test_cache_levels_mean_may_not_come_back() -> None:
    from amane.app.data_usage.models import POLICIES, DataUsageLevel, DataUsageType

    for kind in (DataUsageType.IMAGE_CACHE, DataUsageType.TRAILER_CACHE, DataUsageType.TRANSLATION_CACHE):
        assert POLICIES[kind].level is DataUsageLevel.LOSSY
    assert POLICIES[DataUsageType.ARCHIVE].level is DataUsageLevel.PROTECTED


@pytest.mark.asyncio(loop_scope="function")
async def test_scan_partitions_resources(client: AsyncClient, world: World) -> None:
    items = _by_key((await client.get("data-usage")).json())

    assert (items["data_dir/image_cache"]["size_bytes"], items["data_dir/image_cache"]["file_count"]) == (
        len(PAYLOADS[IMAGE_URL]) + len(DERIVED),  # 外部 URL 引用的图 + 内部 URL 引用的派生图
        2,
    )
    # 上游下架的图可能下不回来: 与「会丢数据」同级, 界面清除前要用户明确确认.
    assert items["data_dir/image_cache"]["level"] == "lossy"
    assert items["data_dir/trailer_cache"]["level"] == "lossy"
    assert (items["data_dir/trailer_cache"]["size_bytes"], items["data_dir/trailer_cache"]["file_count"]) == (5000, 1)
    assert items["data_dir/unreferenced_resources"]["size_bytes"] == len(PAYLOADS[STALE_URL])
    assert items["data_dir/unreferenced_resources"]["level"] == "safe"
    assert (items["data_dir/untracked_resources"]["size_bytes"], items["data_dir/untracked_resources"]["level"]) == (
        77,
        "protected",
    )


@pytest.mark.asyncio(loop_scope="function")
@pytest.mark.parametrize(
    "keys",
    [
        pytest.param([], id="empty"),
        pytest.param(["data_dir/database"], id="protected-db"),
        pytest.param(["data_dir/plugins"], id="protected-plugins"),
        pytest.param(["data_dir/untracked_resources"], id="protected-untracked"),
        pytest.param(["data_dir/database_backup", "data_dir/config"], id="mixed-with-protected"),
        pytest.param(["data_dir/nonsense"], id="unknown-type"),
        pytest.param(["log_dir/database_backup"], id="type-in-wrong-location"),
        pytest.param(["somewhere/app_logs"], id="unknown-location"),
        pytest.param(["library:abc/library_trash"], id="bad-library-id"),
        pytest.param(["library:1/library_undo"], id="protected-undo"),
        pytest.param(["../etc/passwd"], id="path-like"),
        pytest.param(["database_backup"], id="no-location"),
    ],
)
async def test_clear_rejects_invalid_and_protected_without_touching_anything(
    client: AsyncClient, world: World, keys: list[str]
) -> None:
    resp = await client.post("data-usage/clear", json={"keys": keys, "confirm_lossy": True})

    assert resp.status_code == 422
    assert len(list(world.data_dir.glob("amane.db.pre-migrate-*"))) == 2
    assert (world.data_dir / "amane.db").is_file()
    assert (world.log_dir / "app.log").stat().st_size == 700


@pytest.mark.asyncio(loop_scope="function")
async def test_clear_files_stays_in_scope_and_keeps_running_task_logs(client: AsyncClient, world: World) -> None:
    patched = await client.patch("config", json={"backup": {"keep_last": 1, "keep_days": 0, "keep_weeks": 0}})
    assert patched.status_code == 200
    # (fork) 最新的 3 份完整备份总是留着: 补 3 份更新的
    for day in (3, 4, 5):
        _backup(world.data_dir / f"amane.db.pre-migrate-0.3-2026010{day}T000000Z.bak", SMALL_SIZE + day)
    resp = await client.post(
        "data-usage/clear",
        json={
            "keys": ["data_dir/database_backup", "data_dir/gfriends_index", "log_dir/app_logs", "log_dir/task_logs"],
            "confirm_lossy": True,
        },
    )

    assert resp.status_code == 200
    results = {r["key"]: r for r in resp.json()["results"]}
    # (fork) 备份交给后台清理, 接口不等
    assert results.pop("data_dir/database_backup")["status"] == "started"
    await _wait_cleanup()
    status = (await client.get("data-usage/backups/status")).json()
    assert status["running"] is False
    assert (status["last_run"]["deleted"], status["last_run"]["freed_bytes"]) == (2, OLD_SIZE + NEW_SIZE)
    assert results["data_dir/gfriends_index"]["freed_bytes"] == 42
    assert results["log_dir/app_logs"]["freed_bytes"] == 1110
    assert results["log_dir/task_logs"]["freed_bytes"] == 800
    assert all(r["status"] == "cleared" for r in results.values())
    assert resp.json()["freed_bytes"] == 42 + 1110 + 800

    # (fork) 备份按保留规则清: 只删过期的那份
    assert sorted(p.name for p in world.data_dir.glob("amane.db.pre-migrate-*.bak")) == [
        f"amane.db.pre-migrate-0.3-2026010{day}T000000Z.bak" for day in (3, 4, 5)
    ]
    assert not (world.data_dir / "gfriends.json").exists()
    # 数据库、配置、其它类别的东西原样保留.
    assert (world.data_dir / "amane.db").is_file()
    assert (world.data_dir / "config.toml").is_file()
    assert (world.data_dir / "tools" / "realesrgan" / "bin.exe").is_file()
    assert (world.data_dir / "stray.txt").is_file()
    # 当前日志文件被清空而不是删除, 轮转备份被删.
    assert (world.log_dir / "app.log").stat().st_size == 0
    assert (world.log_dir / "request.log").stat().st_size == 0
    assert not (world.log_dir / "app.log.1").exists()
    assert not (world.log_dir / "request.log.2").exists()
    # 执行中与排队中的任务日志保留.
    assert (world.log_dir / "tasks" / f"task-{world.running_task_id}" / "task.log").is_file()
    assert (world.log_dir / "tasks" / f"task-{world.queued_task_id}" / "task.log").is_file()
    assert not (world.log_dir / "tasks" / f"task-{world.done_task_id}").exists()

    again = await client.post(
        "data-usage/clear", json={"keys": ["data_dir/database_backup", "log_dir/task_logs"], "confirm_lossy": True}
    )
    assert [r["status"] for r in again.json()["results"]] == ["started", "nothing"]
    await _wait_cleanup()


@pytest.mark.asyncio(loop_scope="function")
async def test_clear_resources_goes_through_store(app: FastAPI, client: AsyncClient, world: World) -> None:
    store = app.state.runtime.resource_store
    trailer = await store.get_by_url(TRAILER_URL)
    stale = await store.get_by_url(STALE_URL)
    image = await store.get_by_url(IMAGE_URL)
    assert trailer is not None and stale is not None and image is not None
    trailer_file, stale_file, image_file = (store.full_path(r) for r in (trailer, stale, image))

    resp = await client.post(
        "data-usage/clear",
        json={
            "keys": ["data_dir/trailer_cache", "data_dir/unreferenced_resources"],
            "confirm_lossy": True,
            "snapshots": _seen_now(["data_dir/trailer_cache", "data_dir/unreferenced_resources"]),
        },
    )

    assert resp.status_code == 200
    results = {r["key"]: r for r in resp.json()["results"]}
    assert (results["data_dir/trailer_cache"]["removed"], results["data_dir/trailer_cache"]["freed_bytes"]) == (1, 5000)
    assert results["data_dir/unreferenced_resources"]["freed_bytes"] == len(PAYLOADS[STALE_URL])
    # 记录与文件一起没了; 其它类别的资源不动.
    assert await store.get_by_url(TRAILER_URL) is None and not trailer_file.exists()
    assert await store.get_by_url(STALE_URL) is None and not stale_file.exists()
    assert await store.get_by_url(IMAGE_URL) is not None and image_file.is_file()
    assert (world.data_dir / "resources" / "zz" / "orphan.bin").is_file()

    images = await client.post(
        "data-usage/clear",
        json={
            "keys": ["data_dir/image_cache"],
            "confirm_lossy": True,
            "snapshots": _seen_now(["data_dir/image_cache"]),
        },
    )
    assert images.json()["results"][0]["removed"] == 2
    assert await store.get_by_url(IMAGE_URL) is None and not image_file.exists()


@pytest.mark.asyncio(loop_scope="function")
async def test_clear_unreferenced_resources_keeps_provenance_rows(
    app: FastAPI, client: AsyncClient, world: World, tmp_path: Path
) -> None:
    """未引用资源的清除: 带落盘记录 / 重下历史的行只删本机文件、记录保留; 不带的整行删."""
    store = app.state.runtime.resource_store
    lib = _write(tmp_path / "lib" / "stale.mp4", len(PAYLOADS[STALE_URL]))
    assert await store.mark_placed(STALE_URL, lib)
    other = "https://img.example/other.jpg"
    PAYLOADS[other] = _jpeg(6)
    try:
        assert await store.acquire(other, _stub_client()) is not None
        stale = await store.get_by_url(STALE_URL)
        assert stale is not None
        stale_file = store.full_path(stale)

        resp = await client.post(
            "data-usage/clear", json={"keys": ["data_dir/unreferenced_resources"], "confirm_lossy": True}
        )

        assert resp.status_code == 200
        kept = await store.get_by_url(STALE_URL)
        assert kept is not None and kept.meta["placed"] and kept.meta["local"]["state"] == "offloaded"
        assert kept.meta["local"]["reason"] == "data_page_clear:unreferenced_resources"  # 原因记数据页清除而非整理清理
        assert not stale_file.exists()
        assert lib.is_file()
        assert await store.get_by_url(other) is None  # 不带出处的整行删
    finally:
        PAYLOADS.pop(other, None)


@pytest.mark.asyncio(loop_scope="function")
async def test_clear_unreferenced_resources_skips_placed_while_ledger_has_entries(
    app: FastAPI, client: AsyncClient, world: World, tmp_path: Path, test_mode_journal: ChangeJournal
) -> None:
    store = app.state.runtime.resource_store
    lib = _write(tmp_path / "lib" / "stale.mp4", len(PAYLOADS[STALE_URL]))
    assert await store.mark_placed(STALE_URL, lib, test_mode=True)
    stale = await store.get_by_url(STALE_URL)
    assert stale is not None
    await client.post("data-usage/clear", json={"keys": ["data_dir/unreferenced_resources"], "confirm_lossy": True})
    assert store.full_path(stale).exists()  # 测试模式开着: 本机文件是唯一的一份, 不删


@pytest.mark.asyncio(loop_scope="function")
async def test_clear_resource_file_locked_reports_failure_and_keeps_record(
    app: FastAPI, client: AsyncClient, world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = app.state.runtime.resource_store
    original = Path.unlink

    def locked(self: Path, missing_ok: bool = False) -> None:
        if self.name.endswith(".mp4"):
            raise PermissionError("in use")
        original(self, missing_ok=missing_ok)

    monkeypatch.setattr(Path, "unlink", locked)
    resp = await client.post(
        "data-usage/clear",
        json={
            "keys": ["data_dir/trailer_cache"],
            "confirm_lossy": True,
            "snapshots": _seen_now(["data_dir/trailer_cache"]),
        },
    )

    result = resp.json()["results"][0]
    assert result["status"] == "failed"
    assert "in use" in result["error"]
    assert await store.get_by_url(TRAILER_URL) is not None


@pytest.mark.asyncio(loop_scope="function")
async def test_clear_resources_refused_while_tasks_running(
    client: AsyncClient, world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(AppRuntime, "running_task_count", property(lambda _self: 2))

    for keys in (["data_dir/image_cache"], ["data_dir/database_backup", "data_dir/sr_tools"]):
        resp = await client.post(
            "data-usage/clear", json={"keys": keys, "confirm_lossy": True, "snapshots": _seen_now(keys)}
        )
        assert resp.status_code == 409
        assert "任务页" in resp.json()["detail"]
    assert len(list(world.data_dir.glob("amane.db.pre-migrate-*"))) == 2
    assert (world.data_dir / "tools").is_dir()

    # 不涉及 worker 的条目不受影响.
    ok = await client.post("data-usage/clear", json={"keys": ["data_dir/database_backup"], "confirm_lossy": True})
    assert ok.status_code == 200


@pytest.mark.asyncio(loop_scope="function")
async def test_clear_tools_and_models_directories(client: AsyncClient, world: World) -> None:
    resp = await client.post(
        "data-usage/clear", json={"keys": ["data_dir/sr_tools", "data_dir/semantic_models"], "confirm_lossy": True}
    )

    assert [r["freed_bytes"] for r in resp.json()["results"]] == [4000, 6000]
    assert not (world.data_dir / "tools").exists()
    assert not (world.data_dir / "models").exists()
    assert (world.data_dir / "plugins" / "p" / "main.py").is_file()


@pytest.mark.asyncio(loop_scope="function")
async def test_clear_translation_cache_and_semantic_index(app: FastAPI, client: AsyncClient, world: World) -> None:
    runtime: AppRuntime = app.state.runtime
    assert runtime.translation_cache is not None and runtime.repo.embeddings is not None
    cache = runtime.translation_cache
    for index in range(50):
        await cache.put(f"text-{index}" * 50, Language.ZH_CN, MetadataField.TITLE, "prompt", "译文" * 200, "m")
    model = await runtime.repo.embeddings.ensure_model("m", "1", 4)
    rows = [
        EmbeddingWrite(index, EmbeddingKind.COVER, f"https://x/{index}.jpg", None, np.ones(4, dtype=np.float32))
        for index in range(7)
    ]
    assert await runtime.repo.embeddings.upsert(model.id, rows) == 7
    assert (world.data_dir / "translations.db").stat().st_size > 0

    resp = await client.post(
        "data-usage/clear",
        json={"keys": ["data_dir/translation_cache", "data_dir/semantic_index"], "confirm_lossy": True},
    )

    results = {r["key"]: r for r in resp.json()["results"]}
    assert results["data_dir/translation_cache"]["removed"] == 50
    assert results["data_dir/translation_cache"]["freed_bytes"] > 0
    assert await cache.get("text-0" * 50, Language.ZH_CN, MetadataField.TITLE, "prompt", "m") is None
    # 文件仍在 (连接保持打开), 只是内容清空; 清空后可继续写入.
    assert (world.data_dir / "translations.db").is_file()
    await cache.put("again", Language.ZH_CN, MetadataField.TITLE, "prompt", "x", "m")
    assert results["data_dir/semantic_index"]["removed"] == 7
    # 模型登记保留, 向量清空.
    assert await runtime.repo.embeddings.model_id("m", "1") == model.id
    assert await runtime.repo.embeddings.row_count(model.id) == 0


@pytest.mark.asyncio(loop_scope="function")
async def test_clear_agent_sessions_removes_rows_and_directories(
    app: FastAPI, client: AsyncClient, world: World
) -> None:
    runtime: AppRuntime = app.state.runtime
    assert runtime.agent_service is not None
    session = await runtime.repo.create_agent_session()
    assert session.id is not None
    store = runtime.agent_service.store_for(session.id)
    _write(store.root / "events.jsonl", 900)

    resp = await client.post(
        "data-usage/clear",
        json={
            "keys": ["data_dir/agent_sessions"],
            "confirm_lossy": True,
            "snapshots": _seen_now(["data_dir/agent_sessions"]),
        },
    )

    result = resp.json()["results"][0]
    assert result["removed"] == 1 and result["freed_bytes"] >= 900
    assert await runtime.repo.get_agent_session(session.id) is None
    assert not store.root.exists()


def _seen_now(keys: list[str]) -> dict[str, dict[str, object]]:
    """(Q510) 统计时看到的内容: 清资源与会话只清这个时刻之前就有的."""
    return {key: {"through": datetime.now(UTC).isoformat(), "resources_through_id": 10**9} for key in keys}


async def _clear_trash(client: AsyncClient, key: str) -> Response:
    """像界面那样: 先统计, 清除时带回看到的内容."""
    seen = _by_key((await client.get("data-usage", params={"include_libraries": "true"})).json())
    return await client.post(
        "data-usage/clear", json={"keys": [key], "confirm_lossy": True, "snapshots": {key: seen[key]["snapshot"]}}
    )


def _seen(*paths: Path) -> DataSnapshot:
    """和统计时记下的一样."""
    entries: list[TrashSeenEntry] = []
    for path in paths:
        size, files, stamp = child_usage(path)
        entries.append(TrashSeenEntry(name=path.name, size_bytes=size, file_count=files, stamp=stamp))
    return DataSnapshot(trash_entries=entries)


async def _unlocked(app: FastAPI, library_id: int) -> None:
    """删除线程结束、交还库锁以后返回."""
    lock = await app.state.runtime.library_locks.get(library_id)
    async with asyncio.timeout(20):
        async with lock:
            pass


async def _library(client: AsyncClient, root: Path) -> int:
    root.mkdir(parents=True, exist_ok=True)
    created = await client.post("libraries", json={"path": str(root), "scan": False})
    assert created.status_code == 201
    return int(created.json()["id"])


@pytest.mark.asyncio(loop_scope="function")
async def test_library_entries_need_opt_in_and_clear_trash(client: AsyncClient, safe_path: Path) -> None:
    root = safe_path / "lib"
    library_id = await _library(client, root)
    _write(root / TRASH_DIRNAME / "20261207-223000" / "A" / "thumb.jpg", 120)
    _write(root / TRASH_DIRNAME / "legacy" / "x.jpg", 30)
    _write(root / UNDO_DIRNAME / "1-abcd" / "v.mp4", 999)
    _write(root / "A" / "keep.mp4", 10)
    (root / TRASH_DIRNAME / ".ignore").write_bytes(b"")

    assert not [k for k in _by_key((await client.get("data-usage")).json()) if k.startswith("library:")]

    body = (await client.get("data-usage", params={"include_libraries": "true"})).json()
    items = _by_key(body)
    trash = items[f"library:{library_id}/library_trash"]
    undo = items[f"library:{library_id}/library_undo"]
    assert (trash["size_bytes"], trash["file_count"], trash["level"], trash["clearable"]) == (150, 3, "lossy", True)
    assert (undo["size_bytes"], undo["level"], undo["clearable"]) == (999, "protected", False)
    assert body["libraries_included"] is True
    assert any(loc["location"] == f"library:{library_id}" for loc in body["locations"])

    resp = await _clear_trash(client, f"library:{library_id}/library_trash")

    result = resp.json()["results"][0]
    assert (result["status"], result["freed_bytes"], result["removed"], result["moved_to_undo"]) == (
        "cleared",
        150,
        2,
        False,
    )
    assert [p.name for p in (root / TRASH_DIRNAME).iterdir()] == [".ignore"]
    assert (root / "A" / "keep.mp4").is_file()
    assert (root / UNDO_DIRNAME / "1-abcd" / "v.mp4").is_file()


@pytest.mark.asyncio(loop_scope="function")
async def test_library_trash_clear_goes_through_fsops_in_test_mode(
    client: AsyncClient, safe_path: Path, test_mode_journal: object
) -> None:
    root = safe_path / "lib"
    library_id = await _library(client, root)
    kept = _write(root / TRASH_DIRNAME / "batch" / "old.jpg", 64)

    resp = await _clear_trash(client, f"library:{library_id}/library_trash")

    result = resp.json()["results"][0]
    # 测试模式: 没有真删, 整个批次目录挪进 .amane_undo 并记账, 不释放空间.
    assert (result["status"], result["freed_bytes"], result["moved_to_undo"]) == ("cleared", 0, True)
    assert not kept.exists()
    undone = list((root / UNDO_DIRNAME).rglob("old.jpg"))
    assert len(undone) == 1 and undone[0].stat().st_size == 64
    assert get_journal().effective_entries()


@pytest.mark.asyncio(loop_scope="function")
async def test_unreachable_library_reports_error_per_item(client: AsyncClient, safe_path: Path) -> None:
    good_root = safe_path / "good"
    bad_root = safe_path / "bad"
    good_id = await _library(client, good_root)
    bad_id = await _library(client, bad_root)
    _write(good_root / TRASH_DIRNAME / "b" / "x.jpg", 10)
    bad_root.rmdir()

    resp = await client.get("data-usage", params={"include_libraries": "true"})

    assert resp.status_code == 200
    body = resp.json()
    items = _by_key(body)
    bad = items[f"library:{bad_id}/library_trash"]
    assert bad["error"] and bad["clearable"] is False and bad["size_bytes"] == 0
    assert items[f"library:{good_id}/library_trash"]["error"] is None
    assert items[f"library:{good_id}/library_trash"]["size_bytes"] == 10
    assert items["data_dir/database"]["error"] is None
    bad_location = next(loc for loc in body["locations"] if loc["location"] == f"library:{bad_id}")
    assert bad_location["error"]

    key = f"library:{bad_id}/library_trash"
    cleared = await client.post(
        "data-usage/clear", json={"keys": [key], "confirm_lossy": True, "snapshots": {key: {"trash_entries": []}}}
    )
    assert cleared.status_code == 200
    assert cleared.json()["results"][0]["status"] == "nothing"


@pytest.mark.asyncio(loop_scope="function")
async def test_library_scan_timeout_is_per_library(
    app: FastAPI, client: AsyncClient, safe_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = safe_path / "slow"
    library_id = await _library(client, root)

    release = threading.Event()
    threads: list[str] = []

    def stuck(_root: Path) -> tuple[list[object], None]:
        threads.append(threading.current_thread().name)
        release.wait(10)
        return [], None

    monkeypatch.setattr("amane.app.data_usage.scan._scan_library_sync", stuck)
    try:
        for _ in range(2):
            body = await scan_data_usage(app.state.runtime, include_libraries=True, library_timeout=0.05)
            item = next(i for i in body.items if i.key == f"library:{library_id}/library_trash")
            assert item.error is not None and "超时" in item.error
            assert any(i.key == "data_dir/database" for i in body.items)
    finally:
        release.set()
    # 同一路径只起一个线程, 而且不在默认线程池里 (默认池的线程名以 asyncio_ 开头).
    assert len(threads) == 1 and not threads[0].startswith("asyncio")


@pytest.mark.asyncio(loop_scope="function")
async def test_library_trash_clear_gives_up_on_a_dead_share_and_frees_the_lock(
    app: FastAPI, client: AsyncClient, safe_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = safe_path / "dead"
    library_id = await _library(client, root)
    _write(root / TRASH_DIRNAME / "a" / "x.jpg", 10)
    _write(root / TRASH_DIRNAME / "b" / "y.jpg", 10)
    release = threading.Event()
    touched: list[str] = []

    def stuck(path: Path, **_kwargs: object) -> DeleteOutcome:
        touched.append(path.name)
        release.wait(10)
        return DeleteOutcome(status="deleted")

    monkeypatch.setattr("amane.app.data_usage.clear.delete_target", write_in_thread(stuck))
    app.state.runtime.config.update({"trash": {"clear_entry_timeout_seconds": 1}})
    monkeypatch.setattr("amane.concurrency.detached._LEAVE_S", 0.1)
    key = f"library:{library_id}/library_trash"
    try:
        seen = _seen(root / TRASH_DIRNAME / "a", root / TRASH_DIRNAME / "b")
        response = await clear_data_usage(app.state.runtime, [key], confirm_lossy=True, snapshots={key: seen})
        lock = await app.state.runtime.library_locks.get(library_id)
        assert lock.locked()  # 线程还没结束, 库锁不放
        alerts = app.state.runtime.alerts
        assert CODE_TRASH_CLEAR_STUCK in [a.code for a in alerts.items()]
        again = await clear_data_usage(app.state.runtime, [key], confirm_lossy=True, snapshots={key: seen})
        assert "后台收尾" in (again.results[0].error or "")
    finally:
        release.set()
    [result] = response.results
    assert result.status == "failed" and "后台收尾" in (result.error or "")
    await _unlocked(app, library_id)
    assert CODE_TRASH_CLEAR_STUCK not in [a.code for a in alerts.items()]
    assert touched == ["a"]  # 放下以后不再动下一项


@pytest.mark.asyncio(loop_scope="function")
async def test_unknown_library_key_reports_failure_not_crash(client: AsyncClient, world: World) -> None:
    resp = await client.post(
        "data-usage/clear",
        json={
            "keys": ["library:999/library_trash", "log_dir/task_logs"],
            "confirm_lossy": True,
            "snapshots": {"library:999/library_trash": {"trash_entries": []}},
        },
    )

    assert resp.status_code == 200
    results = {r["key"]: r for r in resp.json()["results"]}
    assert results["library:999/library_trash"]["status"] == "failed"
    assert results["log_dir/task_logs"]["status"] == "cleared"


@pytest.mark.asyncio(loop_scope="function")
async def test_clear_keeps_what_arrived_after_the_scan(
    app: FastAPI, client: AsyncClient, safe_path: Path, stop_worker: None
) -> None:
    root = safe_path / "late"
    library_id = await _library(client, root)
    trash = root / TRASH_DIRNAME
    _write(trash / "old" / "a.jpg", 10)
    _write(trash / "shared" / "a.jpg", 20)
    repo = app.state.runtime.repo
    await repo.record_unrestorable(kind="test", title="之前", action="a", entity="e", reason="r")
    _write(app.state.runtime.config.cold.data_dir / "archive" / "undo" / "x" / "f.json.zst", 5)
    keys = [f"library:{library_id}/library_trash", "data_dir/undo_records"]
    seen = _by_key((await client.get("data-usage", params={"include_libraries": "true"})).json())
    snapshots = {key: seen[key]["snapshot"] for key in keys}

    # 统计之后: 新批次、共用批次里又进了东西、新的撤销记录.
    _write(trash / "new" / "b.jpg", 30)
    _write(trash / "shared" / "b.jpg", 40)
    await repo.record_unrestorable(kind="test", title="之后", action="a", entity="e", reason="r")

    without = await client.post("data-usage/clear", json={"keys": keys, "confirm_lossy": True})
    assert without.status_code == 422 and "snapshots" in without.json()["detail"]
    resp = await client.post("data-usage/clear", json={"keys": keys, "confirm_lossy": True, "snapshots": snapshots})

    results = {r["key"]: r for r in resp.json()["results"]}
    assert results[keys[0]]["status"] == "partial" and "shared" in results[keys[0]]["error"]
    assert sorted(p.name for p in trash.iterdir() if p.name != ".ignore") == ["new", "shared"]
    assert (trash / "shared" / "a.jpg").is_file()
    records, total = await repo.list_undo_records(kind="test")
    assert total == 1 and records[0].title == "之后"


@pytest.mark.asyncio(loop_scope="function")
@pytest.mark.parametrize(("written", "passes"), [(True, 2), (False, 1)])
async def test_clear_rechecks_references_and_holds_claims(
    app: FastAPI, client: AsyncClient, world: World, monkeypatch: pytest.MonkeyPatch, written: bool, passes: int
) -> None:
    """列行之后库被写过 (这里引用上了 STALE_URL) 才重新核对引用."""
    runtime: AppRuntime = app.state.runtime
    held: list[bool] = []
    list_all = runtime.resource_store.list_all

    async def refs(repo: Repository) -> tuple[set[str], set[str]]:
        held.append(runtime.worker.claim_gate.held)
        return await collect_live_resource_refs(repo)

    async def listing() -> object:
        rows = await list_all()
        if written:
            await runtime.repo.upsert_metadata("REF-001", thumb_urls=[STALE_URL])
        return rows

    monkeypatch.setattr("amane.app.data_usage.clear.collect_live_resource_refs", refs)
    monkeypatch.setattr(runtime.resource_store, "list_all", listing)
    # world 留着一个执行中的任务, 清除要求空闲.
    assert await runtime.repo.complete_task(world.running_task_id)

    resp = await client.post(
        "data-usage/clear", json={"keys": ["data_dir/unreferenced_resources"], "confirm_lossy": True}
    )

    assert resp.status_code == 200
    assert (await runtime.resource_store.get_by_url(STALE_URL) is not None) == written
    assert held == [True] * passes and not runtime.worker.claim_gate.held


@pytest.mark.asyncio(loop_scope="function")
async def test_clear_rechecks_after_writes_between_batches(
    app: FastAPI, client: AsyncClient, world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """两批之间有 worker 以外的写入引用了待删条目: 不删."""
    runtime: AppRuntime = app.state.runtime
    other = "https://img.example/extra.jpg"
    monkeypatch.setitem(PAYLOADS, other, _jpeg(8))
    assert await runtime.resource_store.acquire(other, _stub_client()) is not None
    monkeypatch.setattr("amane.app.data_usage.clear._RECHECK_EVERY", 1)
    assert await runtime.repo.complete_task(world.running_task_id)
    purge = runtime.resource_store.purge_urls
    gone: list[str] = []
    kept: list[str] = []

    async def spy(urls: list[str], **kwargs: Any) -> object:
        result = await purge(urls, **kwargs)
        if urls and not gone:  # 第一批删完, 引用上还没轮到的那个
            gone.extend(urls)
            kept.extend(url for url in (STALE_URL, other) if url not in urls)
            await runtime.repo.upsert_metadata("REF-001", thumb_urls=kept)
        return result

    monkeypatch.setattr(runtime.resource_store, "purge_urls", spy)

    resp = await client.post(
        "data-usage/clear", json={"keys": ["data_dir/unreferenced_resources"], "confirm_lossy": True}
    )

    assert resp.status_code == 200
    assert kept
    for url in kept:
        assert await runtime.resource_store.get_by_url(url) is not None


@pytest.mark.asyncio(loop_scope="function")
async def test_write_generation_counts_commits_only(repo: Repository) -> None:
    before = repo.write_generation
    await repo.list_task_ids([])
    assert repo.write_generation == before
    await repo.upsert_metadata("GEN-001")
    assert repo.write_generation > before


@pytest.mark.asyncio(loop_scope="function")
@pytest.mark.parametrize(("seconds", "status"), [(1, "failed"), (30, "cleared")])
async def test_trash_clear_list_timeout_setting(
    app: FastAPI, client: AsyncClient, safe_path: Path, monkeypatch: pytest.MonkeyPatch, seconds: int, status: str
) -> None:
    root = safe_path / "slowlist"
    library_id = await _library(client, root)
    _write(root / TRASH_DIRNAME / "a" / "x.jpg", 10)
    app.state.runtime.config.update({"trash": {"clear_list_timeout_seconds": seconds}})

    def slow(directory: Path) -> list[Path]:
        time.sleep(5)  # 远超时限: 事件循环一时被占住也分得出
        return list(directory.iterdir())

    monkeypatch.setattr("amane.app.data_usage.clear._list_children", slow)
    key = f"library:{library_id}/library_trash"
    seen = _seen(root / TRASH_DIRNAME / "a")

    response = await clear_data_usage(app.state.runtime, [key], confirm_lossy=True, snapshots={key: seen})

    assert response.results[0].status == status


@pytest.mark.asyncio(loop_scope="function")
@pytest.mark.parametrize(("seconds", "status"), [(1, "failed"), (600, "cleared")])
async def test_trash_clear_entry_timeout_setting(
    app: FastAPI, client: AsyncClient, safe_path: Path, monkeypatch: pytest.MonkeyPatch, seconds: int, status: str
) -> None:
    root = safe_path / "slowdelete"
    library_id = await _library(client, root)
    _write(root / TRASH_DIRNAME / "a" / "x.jpg", 10)
    app.state.runtime.config.update({"trash": {"clear_entry_timeout_seconds": seconds}})

    def slow(_path: Path, **_kwargs: object) -> DeleteOutcome:
        time.sleep(8)  # 没进展按检查次数累计, 事件循环被占住时比看钟慢, 留足余量
        return DeleteOutcome(status="deleted")

    monkeypatch.setattr("amane.app.data_usage.clear.delete_target", write_in_thread(slow))
    monkeypatch.setattr("amane.concurrency.detached._LEAVE_S", 0.1)  # 停下以后不再等它收尾
    key = f"library:{library_id}/library_trash"
    seen = _seen(root / TRASH_DIRNAME / "a")

    response = await clear_data_usage(app.state.runtime, [key], confirm_lossy=True, snapshots={key: seen})

    assert response.results[0].status == status
    await _unlocked(app, library_id)  # 放下的线程在本用例的事件循环里收尾


@pytest.mark.asyncio(loop_scope="function")
async def test_trash_clear_stuck_while_counting_deletes_nothing_more(
    app: FastAPI, client: AsyncClient, safe_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = safe_path / "count"
    library_id = await _library(client, root)
    trash = root / TRASH_DIRNAME
    _write(trash / "a" / "x.jpg", 10)
    _write(trash / "b" / "y.jpg", 10)
    seen = _seen(trash / "a", trash / "b")
    release = threading.Event()
    touched: list[str] = []

    def counting(path: Path, on_entry: object = None) -> tuple[int, int, str]:
        if path.name == "b":
            release.wait(10)
        return child_usage(path)

    def record(path: Path, **_kwargs: object) -> DeleteOutcome:
        touched.append(path.name)
        return DeleteOutcome(status="deleted")

    monkeypatch.setattr("amane.app.data_usage.clear.child_usage", counting)
    monkeypatch.setattr("amane.app.data_usage.clear.delete_target", write_in_thread(record))
    monkeypatch.setattr("amane.concurrency.detached._LEAVE_S", 0.1)
    app.state.runtime.config.update({"trash": {"clear_entry_timeout_seconds": 1}})
    key = f"library:{library_id}/library_trash"
    try:
        response = await clear_data_usage(app.state.runtime, [key], confirm_lossy=True, snapshots={key: seen})
    finally:
        release.set()
    assert "没有响应" in (response.results[0].error or "")
    await _unlocked(app, library_id)
    assert touched == ["a"]


@pytest.mark.asyncio(loop_scope="function")
async def test_trash_clear_timeout_counts_progress_per_file(
    app: FastAPI, client: AsyncClient, safe_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """一项总时长超过时限, 但一直有进展: 不算没有响应."""
    root = safe_path / "busy"
    library_id = await _library(client, root)
    _write(root / TRASH_DIRNAME / "a" / "x.jpg", 10)
    app.state.runtime.config.update({"trash": {"clear_entry_timeout_seconds": 1}})

    def busy(_path: Path, *, on_file: Callable[[], None], **_kwargs: object) -> DeleteOutcome:
        for _ in range(6):
            time.sleep(0.4)
            on_file()
        return DeleteOutcome(status="deleted")

    monkeypatch.setattr("amane.app.data_usage.clear.delete_target", write_in_thread(busy))
    key = f"library:{library_id}/library_trash"
    seen = _seen(root / TRASH_DIRNAME / "a")

    response = await clear_data_usage(app.state.runtime, [key], confirm_lossy=True, snapshots={key: seen})

    assert response.results[0].status == "cleared"


@pytest.mark.asyncio(loop_scope="function")
async def test_trash_clear_stops_between_files_on_shutdown(
    app: FastAPI, client: AsyncClient, safe_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = safe_path / "closing"
    library_id = await _library(client, root)
    _write(root / TRASH_DIRNAME / "a" / "x.jpg", 10)
    started = threading.Event()

    def endless(_path: Path, *, on_file: Callable[[], None], **_kwargs: object) -> DeleteOutcome:
        started.set()
        for _ in range(400):
            time.sleep(0.05)
            on_file()
        return DeleteOutcome(status="deleted")

    monkeypatch.setattr("amane.app.data_usage.clear.delete_target", write_in_thread(endless))
    key = f"library:{library_id}/library_trash"
    seen = _seen(root / TRASH_DIRNAME / "a")
    request = asyncio.create_task(clear_data_usage(app.state.runtime, [key], confirm_lossy=True, snapshots={key: seen}))
    assert await asyncio.to_thread(started.wait, 10)

    await app.state.runtime.lingering.aclose()

    assert "正在关闭" in ((await request).results[0].error or "")
    await _unlocked(app, library_id)


@pytest.mark.asyncio(loop_scope="function")
async def test_trash_clear_lists_outside_the_default_pool(
    app: FastAPI, client: AsyncClient, safe_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = safe_path / "pool"
    library_id = await _library(client, root)
    _write(root / TRASH_DIRNAME / "a" / "x.jpg", 10)
    threads: list[str] = []

    def listing(directory: Path) -> list[Path]:
        threads.append(threading.current_thread().name)
        return list(directory.iterdir())

    monkeypatch.setattr("amane.app.data_usage.clear._list_children", listing)
    key = f"library:{library_id}/library_trash"
    seen = _seen(root / TRASH_DIRNAME / "a")

    await clear_data_usage(app.state.runtime, [key], confirm_lossy=True, snapshots={key: seen})

    assert len(threads) == 1 and not threads[0].startswith("asyncio")


@pytest.mark.asyncio(loop_scope="function")
async def test_trash_clear_keeps_entry_rebuilt_with_same_name_and_size(
    app: FastAPI, client: AsyncClient, safe_path: Path
) -> None:
    root = safe_path / "rebuilt"
    library_id = await _library(client, root)
    batch = root / TRASH_DIRNAME / "a"
    _write(batch / "x.jpg", 10)
    seen = _seen(batch)
    shutil.rmtree(batch)
    await asyncio.sleep(0.05)  # 修改时间的精度
    _write(batch / "x.jpg", 10)
    key = f"library:{library_id}/library_trash"

    response = await clear_data_usage(app.state.runtime, [key], confirm_lossy=True, snapshots={key: seen})

    assert "有变化" in (response.results[0].error or "")
    assert (batch / "x.jpg").is_file()


@pytest.mark.asyncio(loop_scope="function")
async def test_trash_clear_keeps_entry_that_could_not_be_verified(
    app: FastAPI, client: AsyncClient, safe_path: Path
) -> None:
    root = safe_path / "unverified"
    library_id = await _library(client, root)
    _write(root / TRASH_DIRNAME / "a" / "x.jpg", 10)
    key = f"library:{library_id}/library_trash"
    seen = DataSnapshot(trash_entries=[TrashSeenEntry(name="a", size_bytes=10, file_count=1)])

    response = await clear_data_usage(app.state.runtime, [key], confirm_lossy=True, snapshots={key: seen})

    assert "无法核对" in (response.results[0].error or "")
    assert (root / TRASH_DIRNAME / "a" / "x.jpg").is_file()


def test_child_usage_has_no_stamp_when_something_cannot_be_read(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _write(tmp_path / "item" / "locked" / "x.jpg", 10)
    assert child_usage(tmp_path / "item")[2]
    scandir = os.scandir

    def refuse(path: str) -> object:
        if path.endswith("locked"):
            raise PermissionError(path)
        return scandir(path)

    monkeypatch.setattr("amane.app.data_usage.fs.os.scandir", refuse)

    assert child_usage(tmp_path / "item")[2] == ""


def test_delete_target_stops_before_the_next_file(tmp_path: Path) -> None:
    batch = tmp_path / TRASH_DIRNAME / "batch"
    for name in ("a", "b", "c"):
        _write(batch / name, 1)
    calls = count(1)

    def stop_at_fifth() -> None:  # 前 3 次是删之前数大小
        if next(calls) == 5:
            raise RuntimeError("stop")

    with pytest.raises(RuntimeError):
        delete_target.sync(batch, library_root=tmp_path, on_file=stop_at_fifth)

    assert len(list(batch.iterdir())) == 2


@pytest.mark.asyncio(loop_scope="function")
async def test_claims_are_held_only_for_entries_that_need_an_idle_worker(
    app: FastAPI, client: AsyncClient, stop_worker: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    runtime: AppRuntime = app.state.runtime
    held: dict[str, bool] = {}
    original = clear_module._clear_one

    async def spy(runtime: AppRuntime, parsed: clear_module.ParsedKey, snapshot: DataSnapshot) -> object:
        held[parsed.key] = runtime.worker.claim_gate.held
        return await original(runtime, parsed, snapshot)

    monkeypatch.setattr(clear_module, "_clear_one", spy)
    keys = ["log_dir/app_logs", "data_dir/unreferenced_resources"]

    response = await clear_data_usage(runtime, keys)

    assert held == {"log_dir/app_logs": False, "data_dir/unreferenced_resources": True}
    assert [r.key for r in response.results] == keys


@pytest.mark.asyncio(loop_scope="function")
async def test_undo_watermark_boundaries(repo: Repository) -> None:
    await repo.record_unrestorable(kind="test", title="t", action="a", entity="e", reason="r")
    through_id, through_at = await repo.undo_watermark()
    assert through_at is not None

    assert (await repo.clear_undo(through_id=through_id, through_at=None)).records == 0
    # 删过最大号以后号会被重用: 晚于水位时间的同号记录不清
    earlier = through_at - timedelta(seconds=1)
    assert (await repo.clear_undo(through_id=through_id, through_at=earlier)).records == 0
    assert (await repo.clear_undo(through_id=through_id - 1, through_at=through_at)).records == 0
    assert (await repo.clear_undo(through_id=through_id, through_at=through_at)).records == 1


def test_remove_entry_refuses_paths_outside_root(tmp_path: Path) -> None:
    root = tmp_path / "root"
    inside = _write(root / "a" / "f.txt", 3)
    outside = _write(tmp_path / "rootx" / "f.txt", 3)  # 前缀相同但不在 root 内
    escaped = root / ".." / "rootx" / "f.txt"

    for bad in (outside, escaped, root, tmp_path):
        with pytest.raises(OSError, match="不在允许的范围内"):
            remove_entry(bad, root)
    assert outside.is_file() and root.is_dir()

    remove_entry(inside.parent, root)
    assert not inside.parent.exists()


@requires_symlink
def test_remove_entry_deletes_link_not_target(tmp_path: Path) -> None:
    root = tmp_path / "root"
    target_dir = tmp_path / "elsewhere"
    keep = _write(target_dir / "keep.txt", 3)
    root.mkdir()
    link = root / "link"
    link.symlink_to(target_dir, target_is_directory=True)

    remove_entry(link, root)

    assert not link.exists() and keep.is_file()
    assert walk_usage(root) == (0, 0)


@requires_symlink
def test_walk_usage_skips_links_and_handles_missing(tmp_path: Path) -> None:
    root = tmp_path / "d"
    _write(root / "a.bin", 10)
    _write(root / "sub" / "b.bin", 5)
    outside = _write(tmp_path / "out" / "big.bin", 1000)
    (root / "link").symlink_to(outside.parent, target_is_directory=True)

    assert walk_usage(root) == (15, 2)
    assert walk_usage(root / "a.bin") == (10, 1)
    with pytest.raises(OSError):
        walk_usage(tmp_path / "nope")


@pytest.mark.skipif(sys.platform != "win32", reason="junction 是 Windows 专有")
def test_walk_usage_skips_junctions(tmp_path: Path) -> None:
    root = tmp_path / "d"
    _write(root / "a.bin", 10)
    outside = _write(tmp_path / "out" / "big.bin", 1000)
    make_junction(root / "jn", outside.parent)

    assert walk_usage(root) == (10, 1)


def test_backups_directory_is_a_database_backup() -> None:
    from amane.app.data_usage.models import DataUsageType
    from amane.app.data_usage.scope import classify_data_name

    assert classify_data_name("backups") is DataUsageType.DATABASE_BACKUP
    assert classify_data_name("amane.db.pre-migrate-x.bak") is DataUsageType.DATABASE_BACKUP


@pytest.mark.asyncio(loop_scope="function")
async def test_backup_details_and_clear_never_empties_backups(client: AsyncClient, world: World) -> None:
    nested = "backups/genre-canon/amane.db.pre-migrate-x-20260101T000500Z.bak"
    _backup(world.data_dir / nested, SMALL_SIZE)
    other = "backups/amane.db.before-y-20251201T000000Z.bak"
    _backup(world.data_dir / other, SMALL_SIZE)
    broken = "backups/amane.db.before-z-20250101T000000Z.bak"
    _write(world.data_dir / broken, 300)
    os.utime(world.data_dir / broken, (1_767_225_600, 1_767_225_600))
    assert (await client.patch("config", json={"backup": {"keep_last": 1, "keep_days": 0, "keep_weeks": 0}})).is_success

    body = (await client.get("data-usage/backups")).json()
    entries = {e["name"]: e for e in body["entries"]}
    assert set(entries) == {OLD_BACKUP, NEW_BACKUP, nested, broken, other}
    assert entries[NEW_BACKUP]["reasons"] == ["latest"]
    assert entries[OLD_BACKUP]["drop_reason"] is None  # 最新 3 份之一
    assert entries[other]["drop_reason"] == "expired"  # 还没算指纹, 不当成重复
    assert entries[NEW_BACKUP]["database"] == "amane.db"
    assert body["recent"] == []
    assert entries[NEW_BACKUP]["checked"] is None

    resp = await client.post("data-usage/clear", json={"keys": ["data_dir/database_backup"]})
    (result,) = resp.json()["results"]
    assert result["status"] == "started"
    await _wait_cleanup()
    last = (await client.get("data-usage/backups/status")).json()["last_run"]
    assert last["deleted"] == 1  # 最新 3 份完整的总是留着
    assert [(w["code"], w["target"]) for w in last["warnings"]] == [("failed_check", broken)]
    assert (world.data_dir / NEW_BACKUP).is_file()
    assert (world.data_dir / broken).is_file()

    after = (await client.get("data-usage/backups")).json()
    checked = {e["name"]: (e["checked"], e["reasons"]) for e in after["entries"]}
    assert checked == {
        NEW_BACKUP: ("ok", ["latest"]),
        nested: ("ok", ["latest"]),
        OLD_BACKUP: ("ok", ["latest"]),
        broken: ("bad", ["failed_check"]),
    }
    assert len(after["recent"]) == 1
    (trashed,) = after["trash"]
    assert trashed["file"] == other and trashed["path"].startswith("backups/trash/")
    assert (world.data_dir / trashed["path"]).is_file()
    assert [w["code"] for w in after["warnings"]] == ["failed_check"]


@pytest.mark.asyncio(loop_scope="function")
async def test_confirming_a_drop_that_is_not_there_is_refused(client: AsyncClient, world: World) -> None:
    body = {"name": OLD_BACKUP, "at": "2026-01-01T00:00:00Z", "tables": []}
    for path in ("data-usage/backups/confirm-preview", "data-usage/backups/confirm"):
        resp = await client.post(path, json=body)
        assert (resp.status_code, resp.json()["detail"]) == (409, "changed"), path
    assert (world.data_dir / OLD_BACKUP).is_file()
    runner = get_cleanup_runner()
    assert runner is not None and not runner.running


@pytest.mark.asyncio(loop_scope="function")
async def test_a_full_disk_is_reported_as_such_not_as_a_server_error(
    client: AsyncClient, world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    def full(*_: object, **__: object) -> None:
        raise OSError(errno.ENOSPC, "full")

    monkeypatch.setattr("amane.db.backup_sealed._load", lambda _data: (State(), {}))
    monkeypatch.setattr("amane.db.backup_sealed.save_state", full)

    resp = await client.post("data-usage/backups/dismiss", json={"name": None})

    assert (resp.status_code, resp.json()["detail"]) == (507, "disk_full")


def _database_bytes(items: list[dict], where: dict) -> int:
    return sum(i["size_bytes"] for i in items if i["type"] == "database" and i["location"] == where["location"])


@pytest.mark.asyncio(loop_scope="function")
async def test_parts_add_up_to_the_full_scan(client: AsyncClient, world: World) -> None:
    full = (await client.get("data-usage")).json()
    assert "item_order" not in full
    parts = {
        name: (await client.get("data-usage", params={"part": name})).json()
        for name in ("small", "series_catalog", "resources", "task_logs")
    }
    assert [i["key"] for i in parts["series_catalog"]["items"]] == ["data_dir/series_catalog_cache"]
    assert [i["key"] for i in parts["task_logs"]["items"]] == ["log_dir/task_logs"]
    order = parts["small"]["item_order"]
    top = [*parts["small"]["items"], *parts["series_catalog"]["items"]]
    data = sorted((i for i in top if i["location"] == "data_dir"), key=lambda i: order.index(i["key"]))
    logs = [i for i in parts["small"]["items"] if i["location"] == "log_dir"]
    merged = [*data, *parts["resources"]["items"], *logs, *parts["task_logs"]["items"]]
    for index, where in enumerate(full["locations"]):
        total = sum(body["locations"][index]["total_bytes"] for body in parts.values())
        assert total - _database_bytes(merged, where) == where["total_bytes"] - _database_bytes(full["items"], where)
    # 主库在两次请求之间大小可能变 (WAL), 只比它在不在原位.
    for item in (*merged, *full["items"]):
        if item["type"] == "database":
            item["size_bytes"] = item["file_count"] = 0
        item.get("snapshot", {}).pop("through", None)  # (Q510) 每次扫描各记开始时刻
    assert merged == full["items"]


@pytest.mark.asyncio(loop_scope="function")
async def test_part_cannot_be_combined_with_libraries(client: AsyncClient, world: World) -> None:
    resp = await client.get("data-usage", params={"part": "small", "include_libraries": True})
    assert resp.status_code == 422


@pytest.mark.asyncio(loop_scope="function")
async def test_previous_resources_result(client: AsyncClient, world: World) -> None:
    """(fork) ``previous=true``: 有上一次的资源结果就给它并带时间, 条目不可清; 清除之后不再给."""
    params = {"part": "resources", "previous": True}
    first = (await client.get("data-usage", params=params)).json()
    assert "measured_at" not in first  # 还没有上一次: 现算的
    last = (await client.get("data-usage", params=params)).json()
    assert last["measured_at"]
    assert [(i["key"], i["size_bytes"]) for i in last["items"]] == [(i["key"], i["size_bytes"]) for i in first["items"]]
    assert not any(i["clearable"] for i in last["items"])
    assert "measured_at" not in (await client.get("data-usage", params={"part": "resources"})).json()

    cleared = await client.post("data-usage/clear", json={"keys": ["data_dir/unreferenced_resources"]})
    assert cleared.status_code == 200
    assert "measured_at" not in (await client.get("data-usage", params=params)).json()


@pytest.mark.asyncio(loop_scope="function")
async def test_previous_needs_the_resources_part(client: AsyncClient, world: World) -> None:
    for params in ({"previous": True}, {"previous": True, "part": "small"}):
        assert (await client.get("data-usage", params=params)).status_code == 422


def _count_task_walks(monkeypatch: pytest.MonkeyPatch) -> list[Path]:
    walked: list[Path] = []

    def counting(path: Path, **kwargs: Any) -> tuple[int, int]:
        walked.append(path)
        return walk_usage(path, **kwargs)

    monkeypatch.setattr("amane.app.data_usage.scan.walk_usage", counting)
    return walked


async def _task_logs(client: AsyncClient) -> tuple[int, int]:
    (item,) = (await client.get("data-usage", params={"part": "task_logs"})).json()["items"]
    return item["size_bytes"], item["file_count"]


def _later(monkeypatch: pytest.MonkeyPatch, seconds: float) -> None:
    """扫描看到的现在时间往后拨."""
    now = time.time
    monkeypatch.setattr("amane.app.data_usage.scan.time", SimpleNamespace(time=lambda: now() + seconds))


@pytest.mark.asyncio(loop_scope="function")
async def test_task_log_size_is_not_remembered_right_after_finishing(
    client: AsyncClient, world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    walked = _count_task_walks(monkeypatch)
    assert await _task_logs(client) == (800, 1)
    assert await _task_logs(client) == (800, 1)
    assert len(walked) == 2


@pytest.mark.asyncio(loop_scope="function")
async def test_settled_task_log_is_counted_once_until_rerun_or_removed(
    app: FastAPI, client: AsyncClient, world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    runtime: AppRuntime = app.state.runtime
    task_dir = world.log_dir / "tasks" / f"task-{world.done_task_id}"
    _later(monkeypatch, 3600)
    walked = _count_task_walks(monkeypatch)
    assert await _task_logs(client) == (800, 1)
    # 覆盖写不改目录修改时间: 仍是记住的大小, 也没有再遍历.
    (task_dir / "task.log").write_bytes(b"x" * 900)
    assert await _task_logs(client) == (800, 1)
    assert walked == [task_dir]

    # 重跑过 (finished_at 变了) 就重数.
    finished = await runtime.repo.list_task_finish_times()
    old = finished[world.done_task_id]
    assert old is not None
    finished[world.done_task_id] = old + timedelta(seconds=1)
    monkeypatch.setattr(runtime.repo, "list_task_finish_times", AsyncMock(return_value=finished))
    assert await _task_logs(client) == (900, 1)
    assert len(walked) == 2

    assert world.done_task_id in runtime.task_log_usage
    shutil.rmtree(task_dir)
    assert (await client.get("data-usage", params={"part": "task_logs"})).json()["items"] == []
    assert world.done_task_id not in runtime.task_log_usage


@pytest.mark.asyncio(loop_scope="function")
async def test_failing_part_cancels_the_others_and_keeps_its_error(
    app: FastAPI, client: AsyncClient, world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    runtime: AppRuntime = app.state.runtime
    started = asyncio.Event()
    cancelled = asyncio.Event()

    async def hang() -> list[object]:
        started.set()
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            cancelled.set()
            raise
        return []

    async def fail() -> dict[int, object]:
        await started.wait()
        raise RuntimeError("boom")

    monkeypatch.setattr(runtime.resource_store, "list_refs", hang)
    monkeypatch.setattr(runtime.repo, "list_task_finish_times", fail)
    with pytest.raises(RuntimeError, match="boom"):
        await scan_data_usage(runtime, include_libraries=False)
    assert cancelled.is_set()


@pytest.mark.asyncio(loop_scope="function")
async def test_clearing_task_logs_forgets_remembered_sizes(
    app: FastAPI, client: AsyncClient, world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    runtime: AppRuntime = app.state.runtime
    _later(monkeypatch, 3600)
    assert await _task_logs(client) == (800, 1)
    assert world.done_task_id in runtime.task_log_usage
    resp = await client.post("data-usage/clear", json={"keys": ["log_dir/task_logs"]})
    assert resp.status_code == 200
    assert world.done_task_id not in runtime.task_log_usage


@pytest.mark.asyncio(loop_scope="function")
async def test_task_logs_include_shared_configs_and_clear_removes_them(client: AsyncClient, world: World) -> None:
    tasks = world.log_dir / "tasks"
    ident = shared_config.store(tasks, b"x" * 30)
    assert await _task_logs(client) == (830, 2)
    # 没有任务引用它, 但还有活动任务: 刚用过的不清
    resp = await client.post("data-usage/clear", json={"keys": ["log_dir/task_logs"]})
    assert resp.json()["freed_bytes"] == 800
    assert (tasks / "config" / f"{ident}.json").is_file()
    os.utime(tasks / "config" / f"{ident}.json", (1_767_225_600, 1_767_225_600))
    resp = await client.post("data-usage/clear", json={"keys": ["log_dir/task_logs"]})
    assert resp.json()["freed_bytes"] == 30
    assert not (tasks / "config" / f"{ident}.json").exists()


@pytest.mark.parametrize("trouble", ["cleared_meanwhile", "read_error"])
@pytest.mark.asyncio(loop_scope="function")
async def test_task_log_size_is_not_remembered_when_it_may_be_wrong(
    app: FastAPI, client: AsyncClient, world: World, monkeypatch: pytest.MonkeyPatch, trouble: str
) -> None:
    runtime: AppRuntime = app.state.runtime
    _later(monkeypatch, 3600)

    def walk(path: Path, **kwargs: Any) -> tuple[int, int]:
        if trouble == "read_error":
            kwargs["on_error"](PermissionError("denied"))
        else:  # 数到一半时有人清除
            runtime.task_log_usage.forget([])
        return walk_usage(path, **kwargs)

    monkeypatch.setattr("amane.app.data_usage.scan.walk_usage", walk)
    assert await _task_logs(client) == (800, 1)
    assert world.done_task_id not in runtime.task_log_usage


@pytest.mark.asyncio(loop_scope="function")
async def test_task_log_without_record_is_remembered_only_when_old(
    app: FastAPI, client: AsyncClient, world: World
) -> None:
    runtime: AppRuntime = app.state.runtime
    orphan = _write(world.log_dir / "tasks" / "task-999999" / "task.log", 10)
    assert await _task_logs(client) == (810, 2)
    assert 999999 not in runtime.task_log_usage
    os.utime(orphan, (1_767_225_600, 1_767_225_600))
    assert await _task_logs(client) == (810, 2)
    assert 999999 in runtime.task_log_usage


@pytest.mark.asyncio
async def test_log_retention_forgets_removed_and_half_removed_task_logs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    for task_id in (5, 6):
        log = _write(tmp_path / "tasks" / f"task-{task_id}" / "task.log", 10)
        os.utime(log, (1_767_225_600, 1_767_225_600))
    monkeypatch.setattr(log_retention, "plan", lambda entries, _total, **_kwargs: entries)
    original = shutil.rmtree

    def rmtree(path: Path) -> None:
        if path.name == "task-6":
            raise PermissionError("in use")
        original(path)

    monkeypatch.setattr(log_retention, "shutil", SimpleNamespace(rmtree=rmtree))
    limits = SimpleNamespace(retention_days=0, app_log_keep_days=0, keep_below_bytes=0, max_total_bytes=0)
    config = SimpleNamespace(cold=SimpleNamespace(log_dir=tmp_path), hot=SimpleNamespace(logging=limits))
    forgotten: list[int] = []
    janitor = TrashJanitor(
        cast("Any", SimpleNamespace(list_task_ids=AsyncMock(return_value=set()))),
        cast("Any", config),
        cast("Any", None),
        forget_task_logs=forgotten.extend,
    )
    await janitor.run_logs_once()
    assert sorted(forgotten) == [5, 6]


@pytest.mark.asyncio(loop_scope="function")
async def test_clear_agent_sessions_keeps_those_created_after_the_scan(app: FastAPI, client: AsyncClient) -> None:
    """Q510: 统计之后新建的会话不在这次能清的范围里; 不带统计时的内容直接拒绝."""
    runtime: AppRuntime = app.state.runtime
    old = await runtime.repo.create_agent_session()
    scanned = (await client.get("data-usage")).json()
    (item,) = [i for i in scanned["items"] if i["type"] == "agent_sessions"]
    new = await runtime.repo.create_agent_session()
    assert old.id is not None and new.id is not None
    body = {"keys": [item["key"]], "confirm_lossy": True}

    assert (await client.post("data-usage/clear", json=body)).status_code == 422
    resp = await client.post("data-usage/clear", json={**body, "snapshots": {item["key"]: item["snapshot"]}})

    assert resp.json()["results"][0]["removed"] == 1
    assert await runtime.repo.get_agent_session(old.id) is None
    assert await runtime.repo.get_agent_session(new.id) is not None


@pytest.mark.asyncio(loop_scope="function")
async def test_resources_put_back_after_the_scan_are_not_cleared(
    app: FastAPI, client: AsyncClient, world: World
) -> None:
    """Q510: 统计之后恢复弃置片放回的资源行带着原来的下载时间, 不清."""
    store = app.state.runtime.resource_store
    image = await store.get_by_url(IMAGE_URL)
    assert image is not None
    values = image.model_dump(exclude={"id"}) | {"downloaded_at": datetime(2020, 1, 1, tzinfo=UTC)}

    async def seen_now() -> dict[str, object]:
        return _by_key((await client.get("data-usage")).json())["data_dir/image_cache"]["snapshot"]

    async def clear(snapshot: dict[str, object]) -> None:
        resp = await client.post(
            "data-usage/clear",
            json={
                "keys": ["data_dir/image_cache"],
                "confirm_lossy": True,
                "snapshots": {"data_dir/image_cache": snapshot},
            },
        )
        assert resp.status_code == 200

    seen = await seen_now()
    image_file = store.full_path(image)
    payload = image_file.read_bytes()
    await store.purge_urls([IMAGE_URL], reason="test")  # 统计之后片子弃置, 再恢复: 同一 URL 的行和文件放回来
    image_file.parent.mkdir(parents=True, exist_ok=True)
    image_file.write_bytes(payload)
    assert await store.adopt_row(values)
    # 行号复用 (统计后删过最大的行) 时只靠放回记录认
    for snapshot in (seen, seen | {"resources_through_id": 10**9}):
        await clear(snapshot)
        assert await store.get_by_url(IMAGE_URL) is not None
    await clear(await seen_now())  # 对照: 重新统计后这一行照常清
    assert await store.get_by_url(IMAGE_URL) is None


def _old(path: Path) -> Path:
    _write(path, 7)
    os.utime(path, (time.time() - 3600, time.time() - 3600))
    return path


async def _clear_catalog(app: FastAPI, client: AsyncClient) -> None:
    resp = await client.post(
        "data-usage/clear",
        json={
            "keys": ["data_dir/series_catalog_cache"],
            "confirm_lossy": True,
            "snapshots": _seen_now(["data_dir/series_catalog_cache"]),
        },
    )
    assert resp.status_code == 200


def _catalog_dir(app: FastAPI) -> Path:
    data_dir = app.state.runtime.config.cold.data_dir
    (path,) = [p for p in data_dir_groups(data_dir)[DataUsageType.SERIES_CATALOG_CACHE] if p.is_dir()]
    return path


@pytest.mark.skipif(sys.platform != "win32", reason="junction 是 Windows 专有")
@pytest.mark.asyncio(loop_scope="function")
async def test_clearing_by_time_does_not_enter_junctions(
    app: FastAPI, client: AsyncClient, world: World, tmp_path: Path
) -> None:
    keep = _old(tmp_path / "outside" / "keep.txt")
    cache = _catalog_dir(app)
    old = _old(cache / "old.json")
    make_junction(cache / "jn", keep.parent)

    await _clear_catalog(app, client)

    assert keep.is_file() and not old.exists()


@requires_symlink
@pytest.mark.asyncio(loop_scope="function")
async def test_clearing_by_time_does_not_follow_directory_links(
    app: FastAPI, client: AsyncClient, world: World, tmp_path: Path
) -> None:
    keep = _old(tmp_path / "outside" / "keep.txt")
    cache = _catalog_dir(app)
    old = _old(cache / "old.json")
    (cache / "link").symlink_to(keep.parent, target_is_directory=True)

    await _clear_catalog(app, client)

    assert keep.is_file() and not old.exists()
