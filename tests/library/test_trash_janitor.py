"""回收目录的后台清理 (``TrashJanitor``) 与「回收站」设置: 保留天数、容量上限按库执行."""

from __future__ import annotations

import json
import os
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import TYPE_CHECKING

import pytest

from amane.app.trash_janitor import TrashJanitor
from amane.config import ColdSettings, ConfigManager, HotSettings
from amane.handlers import LibraryTaskLocks
from amane.library import TRASH_DIRNAME, fsops
from amane.library import recycle as recycle_module
from amane.library.recycle import BATCH_LEDGER_NAME, BATCH_MANIFEST_NAME
from amane.library.trash_janitor import purge_expired
from tests.helpers import make_junction

if TYPE_CHECKING:
    from amane.db.repository import Repository

GB = 1024**3


def _batch(root: Path, name: str, *, age_days: float, size: int = 100, kind: str = "delete") -> None:
    batch_dir = root / TRASH_DIRNAME / name
    batch_dir.mkdir(parents=True)
    (batch_dir / "a.bin").write_bytes(b"z" * size)
    started = datetime.now(UTC) - timedelta(days=age_days)
    (batch_dir / BATCH_MANIFEST_NAME).write_text(
        json.dumps({"kind": kind, "started_at": started.isoformat()}), encoding="utf-8"
    )


def _left(root: Path) -> list[str]:
    trash = root / TRASH_DIRNAME
    return sorted(p.name for p in trash.iterdir() if p.is_dir()) if trash.is_dir() else []


def _config(**trash: float) -> ConfigManager:
    return ConfigManager(ColdSettings(), HotSettings.model_validate({"trash": trash}))


@pytest.mark.asyncio(loop_scope="function")
async def test_janitor_retention_days_setting(repo: Repository, tmp_path: Path) -> None:
    """保留天数: 设 5 天清掉 10 天前的, 设 30 天留着, 设 0 不按时间清."""
    root = tmp_path / "lib"
    root.mkdir()
    lib = await repo.create_library(name="t", path=str(root), write_nfo=False)
    assert lib.id is not None
    _batch(root, "old", age_days=10)
    _batch(root, "new", age_days=1)
    locks = LibraryTaskLocks()

    assert await TrashJanitor(repo, _config(retention_days=0), locks).run_once() == {}
    assert _left(root) == ["new", "old"]
    assert await TrashJanitor(repo, _config(retention_days=30), locks).run_once() == {}
    assert _left(root) == ["new", "old"]

    results = await TrashJanitor(repo, _config(retention_days=5), locks).run_once()

    assert _left(root) == ["new"]
    assert results[lib.id].batches == 1


@pytest.mark.asyncio(loop_scope="function")
async def test_janitor_max_gb_setting(repo: Repository, tmp_path: Path) -> None:
    """容量上限 (GB): 设得很小从最旧的批次开始清, 设 0 不按容量清."""
    root = tmp_path / "lib"
    root.mkdir()
    lib = await repo.create_library(name="t", path=str(root), write_nfo=False)
    assert lib.id is not None
    _batch(root, "older", age_days=3, size=2000)
    _batch(root, "newer", age_days=1, size=2000)
    locks = LibraryTaskLocks()

    assert await TrashJanitor(repo, _config(retention_days=0, max_gb=0), locks).run_once() == {}
    assert _left(root) == ["newer", "older"]

    # 3000 字节上限折成 GB.
    results = await TrashJanitor(repo, _config(retention_days=0, max_gb=3000 / GB), locks).run_once()

    assert _left(root) == ["newer"]
    assert results[lib.id].batches == 1


@pytest.mark.asyncio(loop_scope="function")
async def test_janitor_skips_library_whose_lock_is_held(repo: Repository, tmp_path: Path) -> None:
    """同库有整理 / 删除任务持锁时这一轮跳过, 不排队等."""
    root = tmp_path / "lib"
    root.mkdir()
    lib = await repo.create_library(name="t", path=str(root), write_nfo=False)
    assert lib.id is not None
    _batch(root, "old", age_days=90)
    locks = LibraryTaskLocks()
    lock = await locks.get(lib.id)

    async with lock:
        assert await TrashJanitor(repo, _config(retention_days=5), locks).run_once() == {}
    assert _left(root) == ["old"]


@pytest.mark.asyncio(loop_scope="function")
@pytest.mark.parametrize("broken", ["unreadable", "garbled"])
async def test_batch_with_unreadable_ledger_is_kept(
    repo: Repository, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, broken: str
) -> None:
    """(fork) 台账读不出 ≠ 没有台账: 这一批按时间、按容量都不清; 没有台账的照常清."""
    root = tmp_path / "lib"
    root.mkdir()
    lib = await repo.create_library(name="t", path=str(root), write_nfo=False)
    assert lib.id is not None
    _batch(root, "no-ledger", age_days=10)
    _batch(root, "bad", age_days=10)
    ledger = root / TRASH_DIRNAME / "bad" / BATCH_LEDGER_NAME
    ledger.write_text("not json\n", encoding="utf-8")
    if broken == "unreadable":
        real = Path.open

        def open_(self: Path, *args: object, **kwargs: object) -> object:
            if self == ledger:
                raise PermissionError("locked")
            return real(self, *args, **kwargs)  # type: ignore[call-overload]

        monkeypatch.setattr(Path, "open", open_)

    results = await TrashJanitor(repo, _config(retention_days=5, max_gb=0.0000001), LibraryTaskLocks()).run_once()

    assert _left(root) == ["bad"]
    assert results[lib.id].batches == 1
    assert len(results[lib.id].failed) == 1


@pytest.mark.asyncio(loop_scope="function")
async def test_janitor_cleans_trash_dirs_outside_library_roots(repo: Repository, tmp_path: Path) -> None:
    """链接树在库根外时它旁边的回收目录: 同样按保留天数清, 只清有台账的批次."""
    recycle_module.configure_side_trash(tmp_path / "side_trash.txt")
    try:
        links = {name: tmp_path / "links" / name for name in ("ZZT-902",)}
        for name, folder in links.items():
            folder.mkdir(parents=True)
            (folder / f"{name}.strm").write_text("x", encoding="utf-8")
            fsops.remove(folder / f"{name}.strm")
        unlisted = links["ZZT-902"] / TRASH_DIRNAME / "by-hand"
        unlisted.mkdir()
        (unlisted / "keep.txt").write_text("mine", encoding="utf-8")
        for folder in links.values():
            for manifest in (folder / TRASH_DIRNAME).glob(f"*/{BATCH_MANIFEST_NAME}"):
                _age(manifest.parent, days=10)

        await TrashJanitor(repo, _config(retention_days=5), LibraryTaskLocks()).run_once()

        assert not list(links["ZZT-902"].rglob("*.strm"))
        assert (unlisted / "keep.txt").exists()
    finally:
        recycle_module.configure_side_trash(None)


def _age(batch_dir: Path, *, days: int) -> None:
    then = (datetime.now(UTC) - timedelta(days=days)).isoformat()
    manifest = batch_dir / BATCH_MANIFEST_NAME
    manifest.write_text(json.dumps({"kind": "delete", "started_at": then}), encoding="utf-8")
    ledger = batch_dir / BATCH_LEDGER_NAME
    items = [{**json.loads(line), "time": then} for line in ledger.read_text(encoding="utf-8").splitlines()]
    ledger.write_text("".join(json.dumps(item) + "\n" for item in items), encoding="utf-8")


@pytest.mark.skipif(sys.platform != "win32", reason="目录交接点只有 Windows 有")
def test_purging_an_expired_batch_keeps_what_a_nested_junction_points_at(tmp_path: Path) -> None:
    root = tmp_path / "lib"
    target = tmp_path / "outside"
    target.mkdir()
    (target / "keep.bin").write_bytes(b"x")
    _batch(root, "old", age_days=10)
    link = root / TRASH_DIRNAME / "old" / "folder" / "j"
    link.parent.mkdir()
    make_junction(link, target)

    summary = purge_expired.sync(root, retention_days=5, max_bytes=0)

    assert summary.batches == 1
    assert _left(root) == []
    assert not os.path.lexists(link)
    assert (target / "keep.bin").read_bytes() == b"x"


def test_batch_with_a_nested_mount_deletes_nothing(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Q553: 批次里嵌着卷挂载点时整批拒绝: 先列到的兄弟项不删, 批次不改名, 之后可重试."""
    batch = tmp_path / TRASH_DIRNAME / "20260101-000000"
    (batch / "z" / "mnt").mkdir(parents=True)
    (batch / "a.txt").write_text("a", encoding="utf-8")
    monkeypatch.setattr(fsops, "is_name_surrogate_dir", lambda p: Path(p).name == "mnt")
    monkeypatch.setattr(fsops, "is_volume_mount", lambda _p: True)

    with pytest.raises(OSError, match="卷挂载点"):
        recycle_module.remove_batch(batch, fsops.rmtree_nofollow, check_child=fsops.refuse_mounts)

    assert (batch / "a.txt").exists() and (batch / "z" / "mnt").exists()
