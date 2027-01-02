"""(fork, Q425) 扫描、整理、写 NFO、弃置: 片库根下任何一个读写调用不返回时, 任务要么放下结束, 要么在卡住名单里 (告警栏报).

逐个调用试: 第 ``n`` 个调用起全部挂住.
"""

from __future__ import annotations

import asyncio
import builtins
import io
import os
import threading
import time
import traceback
from pathlib import Path
from typing import TYPE_CHECKING, Any

import pytest

from amane.concurrency import detached, stall
from amane.config import HotSettings
from amane.db.models import FacetKind, MediaFileStatus
from amane.db.repo_types import FacetRename
from amane.handlers import (
    NfoFieldSyncHandler,
    NfoFieldSyncPayload,
    OrganizeHandler,
    OrganizePayload,
    RefreshHandler,
    RefreshPayload,
)
from amane.handlers.models import ScanMode
from tests.handlers.test_discard import _make

if TYPE_CHECKING:
    from collections.abc import Callable

    from amane.db.repository import Repository
    from amane.media import ResourceStore

CALLS = [
    (os, name)
    for name in [
        "stat",
        "lstat",
        "scandir",
        "listdir",
        "rename",
        "replace",
        "unlink",
        "remove",
        "mkdir",
        "rmdir",
        "open",
        "utime",
        "chmod",
    ]
]
CALLS += [(os.path, name) for name in ("exists", "lexists", "isdir", "isfile", "islink")]
CALLS += [(io, "open"), (builtins, "open")]


class _DeadShare:
    """``root`` 下的第 ``at`` 个调用起全部挂住. 事件循环线程上的不挂, 记进 ``on_loop``."""

    def __init__(self, patch: pytest.MonkeyPatch, root: Path, at: int) -> None:
        self.root = os.path.normcase(str(root))
        self.at = at
        self.count = 0
        self.released = threading.Event()
        self.loop = threading.get_ident()
        self.local = threading.local()
        self.blocked: list[str] = []
        self.on_loop: list[str] = []
        for owner, name in CALLS:
            self._wrap(patch, owner, name)

    def _wrap(self, patch: pytest.MonkeyPatch, owner: Any, name: str) -> None:
        real = getattr(owner, name)

        def call(*args: Any, **kwargs: Any) -> Any:
            if getattr(self.local, "inside", False) or not args or not isinstance(args[0], (str, os.PathLike)):
                return real(*args, **kwargs)
            path = os.path.normcase(os.fspath(args[0]))
            if not path.startswith(self.root):
                return real(*args, **kwargs)
            self.local.inside = True
            try:
                self.count += 1
                if self.count >= self.at and not self.released.is_set():
                    stack = traceback.extract_stack()[-12:-1]
                    where = " < ".join(
                        f"{Path(f.filename).name}:{f.lineno}:{f.name}" for f in stack[::-1] if "amane" in f.filename
                    )
                    said = f"{name} {path[len(self.root) :]} @ {where}"
                    if threading.get_ident() == self.loop:
                        self.on_loop.append(said)
                    else:
                        self.blocked.append(said)
                        self.released.wait(60)
                return real(*args, **kwargs)
            finally:
                self.local.inside = False

        patch.setattr(owner, name, call)


async def _library(repo: Repository, root: Path) -> tuple[int, int, Path]:
    source = root / "incoming" / "AAA-001.mp4"
    source.parent.mkdir(parents=True)
    source.write_bytes(b"x" * 64)
    library = await repo.create_library(name="lib", path=str(root), write_nfo=True)
    meta = await repo.upsert_metadata(number="AAA-001", studio="Old", title="T")
    assert library.id is not None and meta.id is not None
    await repo.create_media_file(
        library.id, path=str(source), number="AAA-001", status=MediaFileStatus.SCRAPED, metadata_id=meta.id
    )
    return library.id, meta.id, source


async def _prepare(
    case: str, repo: Repository, tmp_path: Path, rar: str, store: ResourceStore
) -> tuple[Path, Callable[[], Any]]:
    if case == "discard":
        found = await _make(repo, tmp_path, rar)
        return found.library_root, lambda: found.discard().handle(found.payload())
    root = tmp_path / "lib"
    library_id, metadata_id, source = await _library(repo, root)
    if case == "scan":
        (root / "incoming" / "AAA-002.mp4").write_bytes(b"y")
        await repo.create_media_file(library_id, path=str(root / "gone" / "AAA-003.mp4"))
        payload = RefreshPayload(
            library_id=library_id, path=str(root), recursive=True, scan={ScanMode.add, ScanMode.remove}, scrape=set()
        )
        return root, lambda: RefreshHandler(repo).handle(payload)
    if case == "organize":
        organize = OrganizeHandler(repo, HotSettings(), store)
        return root, lambda: organize.handle(OrganizePayload(library_id=library_id, path=str(root)))
    source.with_suffix(".nfo").write_text("<movie>\n  <studio>Old</studio>\n</movie>\n", encoding="utf-8")
    sync = NfoFieldSyncHandler(repo, HotSettings())
    renames = [FacetRename(kind=FacetKind.STUDIO, old="Old", new="New")]
    return root, lambda: sync.handle(NfoFieldSyncPayload(renames=renames, metadata_ids=[metadata_id]))


@pytest.mark.asyncio(loop_scope="function")
@pytest.mark.parametrize("n", range(1, 61))
@pytest.mark.parametrize("case", ["scan", "organize", "nfo", "discard"])
async def test_a_dead_share_is_never_silently_waited_for(
    case: str,
    n: int,
    repo: Repository,
    tmp_path: Path,
    fake_rar: str,
    resource_store: ResourceStore,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    root, run = await _prepare(case, repo, tmp_path, fake_rar, resource_store)
    stall.use_limit(lambda: 0.3)
    monkeypatch.setattr(detached, "_LEAVE_S", 0.1)
    detached._ABANDONED.clear()
    detached._HELD_OFF.clear()
    patch = pytest.MonkeyPatch()
    share = _DeadShare(patch, root, n)
    try:
        task = asyncio.create_task(run())
        deadline = time.monotonic() + 6
        while not task.done() and not stall.stuck():  # 进了告警名单就不用再等
            assert time.monotonic() < deadline, f"悄悄挂着: {share.blocked[:1]}"
            await asyncio.wait({task}, timeout=0.05)
    finally:
        share.released.set()
        await asyncio.wait({task}, timeout=20)
        patch.undo()
        stall.use_limit(None)
        detached._ABANDONED.clear()
        detached._HELD_OFF.clear()
