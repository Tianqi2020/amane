"""库内回收目录: 挪入的位置与命名, 批次列表, 还原的校验与互斥边界."""

from __future__ import annotations

import errno
import json
import subprocess
import sys
from datetime import datetime, timedelta
from pathlib import Path

import pytest

from amane.library import (
    BATCH_MANIFEST_NAME,
    TRASH_DIRNAME,
    RestoreItem,
    RestoreOutcome,
    TrashBatch,
    TrashBatchKind,
    list_image_trash,
    move_to_trash,
    restore_from_trash,
    trash,
)


def _batch(kind: TrashBatchKind = TrashBatchKind.ORGANIZE, *, at: datetime | None = None) -> TrashBatch:
    batch = TrashBatch.start(kind)
    if at is not None:
        batch.started_at = at
    return batch


def _write(path: Path, content: bytes = b"x") -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(content)
    return path


def _manifest(batch_dir: Path, started_at: datetime, kind: str = "organize") -> None:
    batch_dir.mkdir(parents=True, exist_ok=True)
    (batch_dir / BATCH_MANIFEST_NAME).write_text(
        json.dumps({"kind": kind, "task_id": None, "started_at": started_at.isoformat()}), encoding="utf-8"
    )


@pytest.mark.parametrize("scope", ["in_library", "outside_library", "no_library"])
def test_move_to_trash_location(tmp_path: Path, scope: str) -> None:
    """库内保留相对库根的路径; 库外与无库时落在目标所在目录旁, 只保留文件名."""
    root = tmp_path / "lib"
    if scope == "in_library":
        target = _write(root / "A" / "B" / "thumb.jpg", b"old")
        expected_root, expected_rel = root / TRASH_DIRNAME, Path("A/B/thumb.jpg")
    else:
        root.mkdir()
        target = _write(tmp_path / "links" / "A" / "thumb.jpg", b"old")
        expected_root, expected_rel = target.parent / TRASH_DIRNAME, Path("thumb.jpg")
    batch = _batch()

    dest = move_to_trash(target, batch, None if scope == "no_library" else root)

    assert not target.exists()
    assert dest == batch.directory(expected_root) / expected_rel
    assert dest.read_bytes() == b"old"
    manifest = json.loads((dest.parents[len(expected_rel.parts) - 1] / BATCH_MANIFEST_NAME).read_text("utf-8"))
    assert manifest["kind"] == "organize"


def test_move_to_trash_name_conflicts_and_batch_dir_collision(tmp_path: Path) -> None:
    """同路径冲突在扩展名前加序号; 同秒的另一个批次对象得到加后缀的目录."""
    root = tmp_path / "lib"
    at = datetime(2026, 12, 7, 22, 30, 0).astimezone()
    first, second = _batch(at=at), _batch(at=at)
    paths = [move_to_trash(_write(root / "thumb.jpg"), batch, root) for batch in (first, first, second)]

    trash = root / TRASH_DIRNAME
    assert [p.relative_to(trash).as_posix() for p in paths] == [
        "20261207-223000/thumb.jpg",
        "20261207-223000/thumb (1).jpg",
        "20261207-223000-1/thumb.jpg",
    ]


def test_list_image_trash_filters_orders_and_marks(tmp_path: Path) -> None:
    """无清单的目录与损坏清单不列出; 批次按开始时间倒序; 标出原位置是否已有文件."""
    root = tmp_path / "lib"
    trash = root / TRASH_DIRNAME
    now = datetime(2026, 12, 7, 22, 0, 0).astimezone()
    _manifest(trash / "old", now - timedelta(days=1))
    _write(trash / "old" / "A" / "poster.jpg", b"12345")
    _manifest(trash / "new", now, kind="restore")
    _write(trash / "new" / "A" / "thumb.jpg", b"1")
    _write(trash / "legacy" / "x.jpg")
    (trash / "broken").mkdir()
    (trash / "broken" / BATCH_MANIFEST_NAME).write_text("{not json", encoding="utf-8")
    _write(trash / "broken" / "y.jpg")
    _write(root / "A" / "thumb.jpg")

    listing = list_image_trash.sync(root)

    assert [b.name for b in listing.batches] == ["new", "old"]
    assert listing.truncated is False
    assert listing.batches[0].manifest.kind is TrashBatchKind.RESTORE
    assert [(e.path, e.size, e.original_exists) for b in listing.batches for e in b.entries] == [
        ("A/thumb.jpg", 1, True),
        ("A/poster.jpg", 5, False),
    ]


@pytest.mark.parametrize(("limit", "truncated", "count"), [(3, False, 3), (2, True, 2), (1, True, 1)])
def test_list_image_trash_truncates(tmp_path: Path, limit: int, truncated: bool, count: int) -> None:
    root = tmp_path / "lib"
    batch_dir = root / TRASH_DIRNAME / "b1"
    _manifest(batch_dir, datetime(2026, 12, 7).astimezone())
    for i in range(3):
        _write(batch_dir / f"{i}.jpg")

    listing = list_image_trash.sync(root, limit=limit)

    assert listing.truncated is truncated
    assert sum(len(b.entries) for b in listing.batches) == count


def test_list_image_trash_without_trash_dir(tmp_path: Path) -> None:
    assert list_image_trash.sync(tmp_path).batches == []


def _setup_batch(root: Path, files: dict[str, bytes] | None = None, name: str = "b1") -> Path:
    batch_dir = root / TRASH_DIRNAME / name
    _manifest(batch_dir, datetime(2026, 12, 7).astimezone())
    for rel, content in (files or {}).items():
        _write(batch_dir / rel, content)
    return batch_dir


def test_restore_success_displaces_existing_and_prunes_batch(tmp_path: Path) -> None:
    """原位置已有文件时先挪进还原批次; 批次里只剩清单时整个批次目录删除; 父目录按需创建."""
    root = tmp_path / "lib"
    batch_dir = _setup_batch(root, {"A/thumb.jpg": b"old", "B/C/poster.jpg": b"oldp"})
    _write(root / "A" / "thumb.jpg", b"current")
    restore = _batch(TrashBatchKind.RESTORE)
    items = [RestoreItem(batch="b1", path="A/thumb.jpg"), RestoreItem(batch="b1", path="B/C/poster.jpg")]

    results = restore_from_trash.sync(root, items, restore)

    assert [r.outcome for r in results] == [RestoreOutcome.RESTORED, RestoreOutcome.RESTORED]
    assert (root / "A" / "thumb.jpg").read_bytes() == b"old"
    assert (root / "B" / "C" / "poster.jpg").read_bytes() == b"oldp"
    assert not batch_dir.exists()
    (displaced,) = (root / TRASH_DIRNAME).glob("*/A/thumb.jpg")
    assert displaced.read_bytes() == b"current"
    listing = list_image_trash.sync(root)
    assert [b.manifest.kind for b in listing.batches] == [TrashBatchKind.RESTORE]


def test_restore_partial_keeps_batch(tmp_path: Path) -> None:
    root = tmp_path / "lib"
    batch_dir = _setup_batch(root, {"a.jpg": b"1", "b.jpg": b"2"})

    results = restore_from_trash.sync(root, [RestoreItem(batch="b1", path="a.jpg")], _batch())

    assert results[0].outcome is RestoreOutcome.RESTORED
    assert (batch_dir / "b.jpg").exists()
    assert (batch_dir / BATCH_MANIFEST_NAME).exists()


@pytest.mark.parametrize(
    ("batch", "path", "outcome", "message"),
    [
        ("b1", "gone.jpg", RestoreOutcome.MISSING, None),
        ("nobatch", "a.jpg", RestoreOutcome.MISSING, None),
        ("b1", "../outside.jpg", RestoreOutcome.FAILED, "路径不合法"),
        ("b1", "A/../../outside.jpg", RestoreOutcome.FAILED, "路径不合法"),
        ("b1", "/etc/passwd", RestoreOutcome.FAILED, "路径不合法"),
        ("b1", "C:/Windows/x.jpg", RestoreOutcome.FAILED, "路径不合法"),
        ("b1", "A\\a.jpg", RestoreOutcome.FAILED, "路径不合法"),
        ("b1", "", RestoreOutcome.FAILED, "路径不合法"),
        ("b1", "A//a.jpg", RestoreOutcome.FAILED, "路径不合法"),
        ("b1", BATCH_MANIFEST_NAME, RestoreOutcome.FAILED, "清单"),
        ("b1", f"{TRASH_DIRNAME}/x.jpg", RestoreOutcome.FAILED, "回收目录"),
        ("..", "a.jpg", RestoreOutcome.FAILED, "批次名不合法"),
        ("b1/..", "a.jpg", RestoreOutcome.FAILED, "批次名不合法"),
        ("", "a.jpg", RestoreOutcome.FAILED, "批次名不合法"),
        ("legacy", "x.jpg", RestoreOutcome.FAILED, "没有清单"),
        ("b1", "A", RestoreOutcome.FAILED, "不是普通文件"),
    ],
)
def test_restore_rejects_invalid_items(
    tmp_path: Path, batch: str, path: str, outcome: RestoreOutcome, message: str | None
) -> None:
    """目录穿越、绝对路径、清单本身、无清单批次等一律不动磁盘."""
    root = tmp_path / "lib"
    _setup_batch(root, {"a.jpg": b"1", "A/a.jpg": b"2"})
    _write(root / TRASH_DIRNAME / "legacy" / "x.jpg")
    _write(tmp_path / "outside.jpg", b"keep")
    before = sorted(p.relative_to(tmp_path).as_posix() for p in tmp_path.rglob("*"))

    (result,) = restore_from_trash.sync(root, [RestoreItem(batch=batch, path=path)], _batch())

    assert result.outcome is outcome
    if message is not None:
        assert result.error is not None
        assert message in result.error
    assert sorted(p.relative_to(tmp_path).as_posix() for p in tmp_path.rglob("*")) == before


def test_restore_rejects_symlink_escape(tmp_path: Path) -> None:
    """批次里的符号链接 (文件或目录) 指向库外时拒绝, 不读取也不移动链接目标."""
    root = tmp_path / "lib"
    batch_dir = _setup_batch(root)
    outside = tmp_path / "outside"
    _write(outside / "secret.jpg", b"s")
    try:
        (batch_dir / "link.jpg").symlink_to(outside / "secret.jpg")
        (batch_dir / "dir").symlink_to(outside, target_is_directory=True)
    except OSError:
        pytest.skip("当前环境不能创建符号链接")

    results = restore_from_trash.sync(
        root, [RestoreItem(batch="b1", path="link.jpg"), RestoreItem(batch="b1", path="dir/secret.jpg")], _batch()
    )

    assert [r.outcome for r in results] == [RestoreOutcome.FAILED, RestoreOutcome.FAILED]
    assert (outside / "secret.jpg").read_bytes() == b"s"
    assert not (root / "link.jpg").exists()
    assert not (root / "dir").exists()


def test_restore_move_failure_rolls_back_displaced_file(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """还原时回收文件移不回去, 已挪走的现有文件放回原位, 并报告失败."""
    root = tmp_path / "lib"
    _setup_batch(root, {"a.jpg": b"old"})
    _write(root / "a.jpg", b"current")
    real_move = trash._move

    def flaky(source: Path, dest: Path) -> None:
        if source.parent.name == "b1":
            raise PermissionError("denied")
        real_move(source, dest)

    monkeypatch.setattr(trash, "_move", flaky)

    (result,) = restore_from_trash.sync(root, [RestoreItem(batch="b1", path="a.jpg")], _batch())

    assert result.outcome is RestoreOutcome.FAILED
    assert result.error is not None
    assert "denied" in result.error
    assert (root / "a.jpg").read_bytes() == b"current"
    assert (root / TRASH_DIRNAME / "b1" / "a.jpg").read_bytes() == b"old"


@pytest.mark.skipif(sys.platform != "win32", reason="junction 只存在于 Windows")
def test_junction_in_batch_is_not_listed_or_restored(tmp_path: Path) -> None:
    """批次里的目录链接 (junction) 指向库外时: 不列出其内容, 还原经由它的路径被拒绝, 目标文件不动."""
    root = tmp_path / "lib"
    batch_dir = _setup_batch(root, {"keep/a.jpg": b"1"})
    outside = tmp_path / "outside"
    _write(outside / "secret.jpg", b"s")
    link = batch_dir / "jct"
    subprocess.run(["cmd", "/c", "mklink", "/J", str(link), str(outside)], check=True, capture_output=True)
    assert link.is_junction()

    listing = list_image_trash.sync(root)
    (result,) = restore_from_trash.sync(root, [RestoreItem(batch="b1", path="jct/secret.jpg")], _batch())

    assert [e.path for b in listing.batches for e in b.entries] == ["keep/a.jpg"]
    assert result.outcome is RestoreOutcome.FAILED
    assert (outside / "secret.jpg").read_bytes() == b"s"
    assert not (root / "jct").exists()


def test_restore_prunes_only_emptied_chain(tmp_path: Path) -> None:
    """还原后只从该文件所在目录向上删除已空的目录; 批次里其它残留 (含空目录) 不被遍历清除."""
    root = tmp_path / "lib"
    batch_dir = _setup_batch(root, {"A/B/x.jpg": b"1", "A/other.jpg": b"2"})
    (batch_dir / "empty_elsewhere").mkdir()

    restore_from_trash.sync(root, [RestoreItem(batch="b1", path="A/B/x.jpg")], _batch())

    assert not (batch_dir / "A" / "B").exists()
    assert (batch_dir / "A" / "other.jpg").exists()
    assert (batch_dir / "empty_elsewhere").is_dir()


@pytest.mark.skipif(sys.platform != "win32", reason="大小写不敏感的文件系统")
@pytest.mark.parametrize(
    "path", [BATCH_MANIFEST_NAME.upper(), TRASH_DIRNAME.upper() + "/x.jpg", "A/../" + BATCH_MANIFEST_NAME]
)
def test_restore_rejects_case_variants(tmp_path: Path, path: str) -> None:
    """大小写变体指向清单或回收目录时同样拒绝, 清单不被移动."""
    root = tmp_path / "lib"
    batch_dir = _setup_batch(root, {"a.jpg": b"1"})
    _write(root / TRASH_DIRNAME / "x.jpg")

    (result,) = restore_from_trash.sync(root, [RestoreItem(batch="b1", path=path)], _batch())

    assert result.outcome is RestoreOutcome.FAILED
    assert (batch_dir / BATCH_MANIFEST_NAME).exists()
    assert not (root / BATCH_MANIFEST_NAME).exists()


def _cross_device(monkeypatch: pytest.MonkeyPatch, error: OSError) -> None:
    def rename(self: Path, target: Path) -> Path:
        raise error

    monkeypatch.setattr(Path, "rename", rename)


def test_move_falls_back_to_copy_only_across_devices(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """跨设备改名失败时复制后删除源, 内容与目标一致."""
    source = _write(tmp_path / "a.jpg", b"data")
    dest = tmp_path / "out" / "a.jpg"
    dest.parent.mkdir()
    _cross_device(monkeypatch, OSError(errno.EXDEV, "cross-device"))

    trash._move(source, dest)

    assert dest.read_bytes() == b"data"
    assert not source.exists()


@pytest.mark.parametrize(
    "error", [PermissionError(errno.EACCES, "denied"), OSError(errno.ENOSPC, "full"), FileNotFoundError("gone")]
)
def test_move_does_not_copy_on_other_errors(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, error: OSError) -> None:
    """非跨设备的改名失败直接抛出, 不尝试复制, 源与目标都不变."""
    source = _write(tmp_path / "a.jpg", b"data")
    dest = tmp_path / "b.jpg"
    _cross_device(monkeypatch, error)

    with pytest.raises(OSError):
        trash._move(source, dest)

    assert source.read_bytes() == b"data"
    assert not dest.exists()


def test_move_fallback_never_overwrites_existing_dest(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """回退复制遇到已存在的目标时失败, 目标原内容与源都保留."""
    source = _write(tmp_path / "a.jpg", b"new")
    dest = _write(tmp_path / "b.jpg", b"existing")
    _cross_device(monkeypatch, OSError(errno.EXDEV, "cross-device"))

    with pytest.raises(FileExistsError):
        trash._move(source, dest)

    assert dest.read_bytes() == b"existing"
    assert source.read_bytes() == b"new"


def test_restore_duplicate_original_path_restores_first_only(tmp_path: Path) -> None:
    """两个批次里同一原位置的版本在一个请求里只还原第一条, 后一条失败且文件仍在回收目录."""
    root = tmp_path / "lib"
    _setup_batch(root, {"A/thumb.jpg": b"v1"}, name="b1")
    second = _setup_batch(root, {"A/thumb.jpg": b"v2", "A/poster.jpg": b"p"}, name="b2")
    items = [
        RestoreItem(batch="b2", path="A/thumb.jpg"),
        RestoreItem(batch="b1", path="A/thumb.jpg"),
        RestoreItem(batch="b2", path="A/poster.jpg"),
    ]

    results = restore_from_trash.sync(root, items, _batch())

    assert [r.outcome for r in results] == [RestoreOutcome.RESTORED, RestoreOutcome.FAILED, RestoreOutcome.RESTORED]
    assert results[1].error == "本次请求中原位置重复"
    assert (root / "A" / "thumb.jpg").read_bytes() == b"v2"
    assert (root / TRASH_DIRNAME / "b1" / "A" / "thumb.jpg").read_bytes() == b"v1"
    assert not second.exists()
