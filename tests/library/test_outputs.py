"""第三层成果清单: 写盘原语在测试模式开 / 关时都记, 撤回追加 undone, 记失败不挡写盘, 核对四种情形."""

import asyncio
import os
import shutil
import sqlite3
import sys
import threading
from collections.abc import Iterator
from pathlib import Path
from types import SimpleNamespace

import pytest

from amane.db.repository import Repository
from amane.enums import LinkMode, MoveMode
from amane.library import fsops
from amane.library import outputs as outputs_module
from amane.library import outputs_check as outputs_check_module
from amane.library.journal import ChangeJournal, set_journal
from amane.library.outputs import (
    UNDO_RESTORE_NOTE,
    OutputKind,
    OutputOwner,
    OutputQuery,
    OutputsStore,
    infer_kind,
    normalize_path,
    output_key,
    output_owner,
    owned_by,
    owner_of_media,
    record_write,
    set_outputs,
)
from amane.library.outputs_check import CheckStatus, check_batch, check_row, text_diff
from amane.library.rules import TRASH_DIRNAME
from amane.library.undo import plan_undo, undo_fs_entry
from amane.organize.file import execute_organize
from amane.organize.link import create_video_link
from amane.sources.safeopen import DatabaseUnavailable


@pytest.fixture
def store(tmp_path: Path) -> Iterator[OutputsStore]:
    created = OutputsStore(tmp_path / "_data" / "outputs.db", busy_timeout_s=0.05)
    created.version_source = lambda: "test-version"
    created.task_id_source = lambda: 7
    previous = set_outputs(created)
    yield created
    set_outputs(previous)
    created.close()


@pytest.fixture
def root(tmp_path: Path) -> Path:
    path = tmp_path / "lib"
    path.mkdir()
    return path


def current(store: OutputsStore, **kw) -> list[dict]:
    rows, _ = store.list_rows(OutputQuery(**kw), limit=500)
    return sorted(rows, key=lambda r: r["id"])


def by_path(store: OutputsStore, root: Path) -> dict[str, dict]:
    return {str(Path(r["path"]).relative_to(root)).replace("\\", "/"): r for r in current(store)}


# --- 路径规范化 ---


def test_key_folds_dotdot_and_separators(tmp_path: Path) -> None:
    messy = tmp_path / "a" / ".." / "b" / "x.nfo"
    assert normalize_path(messy) == str(tmp_path / "b" / "x.nfo")
    assert output_key(messy) == output_key(tmp_path / "b" / "x.nfo")


@pytest.mark.skipif(sys.platform != "win32", reason="Windows 的大小写与分隔符口径")
def test_key_is_case_and_separator_insensitive_on_windows(tmp_path: Path) -> None:
    upper = str(tmp_path / "Lib" / "A.NFO")
    assert output_key(upper) == output_key(upper.lower().replace("\\", "/"))
    assert output_key("\\\\?\\" + upper) == output_key(upper)


@pytest.mark.skipif(sys.platform != "win32", reason="UNC 路径只在 Windows 上有意义")
def test_unc_path_keeps_share_prefix() -> None:
    assert normalize_path("\\\\NAS\\video\\a\\..\\b.nfo") == "\\\\NAS\\video\\b.nfo"
    assert output_key("\\\\?\\UNC\\NAS\\video\\b.nfo") == output_key("\\\\nas\\VIDEO\\b.nfo")


@pytest.mark.skipif(sys.platform == "win32", reason="Linux 上大小写有区别")
def test_key_is_case_sensitive_on_posix(tmp_path: Path) -> None:
    assert output_key(tmp_path / "A.nfo") != output_key(tmp_path / "a.nfo")


def test_infer_kind_by_name() -> None:
    cases = {
        "a/X-123.nfo": OutputKind.NFO,
        "a/X-123-poster.jpg": OutputKind.POSTER,
        "a/fanart.jpg": OutputKind.FANART,
        "a/thumb.jpg": OutputKind.THUMB,
        "a/extrafanart/extrafanart-1.jpg": OutputKind.EXTRAFANART,
        "a/.actors/a.jpg": OutputKind.ACTOR_IMAGE,
        "a/X-123-trailer.mp4": OutputKind.TRAILER,
        "a/X-123.mp4": OutputKind.VIDEO,
        "a/X-123.srt": OutputKind.SUBTITLE,
        "a/X-123.strm": OutputKind.STRM,
        "a/x.bif": OutputKind.OTHER,
    }
    assert {name: infer_kind(name) for name in cases} == cases


# --- 写盘原语 (测试模式关) ---


def test_create_records_fingerprint_and_content(store: OutputsStore, root: Path) -> None:
    nfo = root / "X-1" / "X-1.nfo"
    nfo.parent.mkdir()
    with output_owner(metadata_id=5, media_file_id=6, number="X-1", library_id=2):
        fsops.create(
            nfo, lambda: nfo.write_text("<movie><title>a</title></movie>\n", encoding="utf-8"), library_root=root
        )
    (row,) = current(store)
    assert (row["action"], row["kind"], row["entry"]) == ("create", "nfo", "file")
    assert (row["metadata_id"], row["media_file_id"], row["number"], row["library_id"]) == (5, 6, "X-1", 2)
    assert (row["task_id"], row["code_version"], row["test_mode"]) == (7, "test-version", 0)
    assert row["size"] == nfo.stat().st_size and len(row["sha256"]) == 64
    assert store.content_of(row["id"]) == nfo.read_bytes()
    assert row["path"] == str(nfo)


def test_images_keep_fingerprint_but_no_content(store: OutputsStore, root: Path) -> None:
    poster = root / "poster.jpg"
    fsops.create(poster, lambda: poster.write_bytes(b"\xff\xd8jpeg"), library_root=root, kind=OutputKind.POSTER)
    (row,) = current(store)
    assert row["kind"] == "poster" and row["sha256"] and not row["has_content"]


def test_second_write_supersedes_first(store: OutputsStore, root: Path) -> None:
    nfo = root / "a.nfo"
    fsops.create(nfo, lambda: nfo.write_text("one"), library_root=root)
    fsops.remove(nfo, library_root=root)
    fsops.create(nfo, lambda: nfo.write_text("two"), library_root=root)
    fsops.create(nfo, lambda: nfo.write_text("three!"), library_root=root)
    rows, total = store.list_rows(OutputQuery(include_history=True), limit=50)
    assert total == 4
    (now,) = current(store)
    assert now["action"] == "replace" and now["size"] == 6
    history = sorted(rows, key=lambda r: r["id"])
    assert [r["superseded_by"] for r in history] == [history[1]["id"], history[2]["id"], history[3]["id"], None]
    assert [r["action"] for r in history] == ["create", "remove", "create", "replace"]


def test_move_records_out_and_in_and_trash_moves_record_only_one_side(store: OutputsStore, root: Path) -> None:
    src = root / "in" / "v.mp4"
    src.parent.mkdir()
    src.write_bytes(b"video-bytes")
    dest = root / "out" / "v.mp4"
    dest.parent.mkdir()
    fsops.move(src, dest, library_root=root)
    rows = by_path(store, root)
    assert rows["in/v.mp4"]["action"] == "move_out" and rows["in/v.mp4"]["to_path"] == str(dest)
    assert rows["out/v.mp4"]["action"] == "move_in" and rows["out/v.mp4"]["from_path"] == str(src)
    assert rows["out/v.mp4"]["kind"] == "video" and rows["out/v.mp4"]["size"] == len(b"video-bytes")

    fsops.remove(dest, library_root=root)  # 测试模式关: 挪进回收目录
    gone = by_path(store, root)["out/v.mp4"]
    assert gone["action"] == "remove" and TRASH_DIRNAME in gone["to_path"]
    assert not any(TRASH_DIRNAME in r["path"] for r in current(store))


def test_directory_remove_and_move_follow_children(store: OutputsStore, root: Path) -> None:
    folder = root / "film"
    folder.mkdir()
    nfo = folder / "a.nfo"
    fsops.create(nfo, lambda: nfo.write_text("x"), library_root=root)
    written_sha = by_path(store, root)["film/a.nfo"]["sha256"]
    moved = root / "film2"
    fsops.move(folder, moved, library_root=root)
    rows = by_path(store, root)
    assert rows["film/a.nfo"]["action"] == "move_out" and rows["film2/a.nfo"]["action"] == "move_in"
    assert rows["film2/a.nfo"]["sha256"] == written_sha and rows["film2/a.nfo"]["has_content"]
    fsops.remove_tree(moved, library_root=root)
    assert by_path(store, root)["film2/a.nfo"]["action"] == "remove"


def test_purge_is_recorded(store: OutputsStore, root: Path) -> None:
    victim = root / "x.nfo"
    fsops.create(victim, lambda: victim.write_text("x"), library_root=root)
    fsops.remove(victim, library_root=root)
    trashed = next((root / TRASH_DIRNAME).rglob("x.nfo"))
    batch_dir = next(p for p in (root / TRASH_DIRNAME).iterdir() if p.is_dir())
    fsops.purge(batch_dir, library_root=root, reason="test")
    # 回收目录里的清理不是成果的变化: 不在回收目录里记行 (原路径那行 remove 的 to_path 已指向回收位置).
    assert [r for r in current(store) if TRASH_DIRNAME in r["path"]] == []
    (row,) = current(store)
    assert row["path"] == str(victim) and row["action"] == "remove" and TRASH_DIRNAME in row["to_path"]
    assert not trashed.exists()


def test_failed_make_records_nothing_and_half_made_file_is_noted(store: OutputsStore, root: Path) -> None:
    clean = root / "clean.nfo"

    def boom() -> None:
        raise OSError("disk full")

    with pytest.raises(OSError):
        fsops.create(clean, boom, library_root=root)
    assert current(store) == []

    partial = root / "partial.jpg"

    def half() -> None:
        partial.write_bytes(b"half")
        raise OSError("connection lost")

    with pytest.raises(OSError):
        fsops.create(partial, half, library_root=root)
    (row,) = current(store)
    assert row["action"] == "create" and "半成品" in row["note"]


def test_half_done_move_records_destination(store: OutputsStore, root: Path) -> None:
    src, dest = root / "a.mp4", root / "b.mp4"
    src.write_bytes(b"data")

    def copy_then_fail(source: Path, target: Path) -> None:
        shutil.copyfile(source, target)
        raise OSError("cannot delete source")

    with pytest.raises(OSError):
        fsops.move(src, dest, library_root=root, mover=copy_then_fail)
    (row,) = current(store)
    assert row["path"] == str(dest) and row["action"] == "move_in" and "半成功" in row["note"]


def test_no_owner_leaves_columns_empty(store: OutputsStore, root: Path) -> None:
    nfo = root / "a.nfo"
    fsops.create(nfo, lambda: nfo.write_text("x"), library_root=root)
    (row,) = current(store)
    assert (row["metadata_id"], row["media_file_id"], row["number"]) == (None, None, None)


def test_library_id_filled_from_registered_root(store: OutputsStore, root: Path) -> None:
    store.register_libraries([(root, 9)])
    nfo = root / "a.nfo"
    fsops.create(nfo, lambda: nfo.write_text("x"), library_root=root)
    assert current(store)[0]["library_id"] == 9


def test_in_place_overwrite_helper_records_replace(store: OutputsStore, root: Path) -> None:
    nfo = root / "a.nfo"
    nfo.write_text("old")
    nfo.write_text("brand new")
    record_write(nfo, kind=OutputKind.NFO, library_root=root, existed=True)
    (row,) = current(store)
    assert row["action"] == "replace" and row["size"] == len("brand new")


def test_disabled_store_does_nothing(tmp_path: Path) -> None:
    previous = set_outputs(OutputsStore(None))
    try:
        nfo = tmp_path / "a.nfo"
        fsops.create(nfo, lambda: nfo.write_text("x"))
        assert nfo.exists()
        assert not list(tmp_path.glob("**/outputs*"))
    finally:
        set_outputs(previous)


def test_file_created_lazily(store: OutputsStore, tmp_path: Path) -> None:
    assert store.path is not None and not store.path.exists()
    assert store.summary()["current"] == 0
    assert not store.path.exists()


# --- 整理一部片 (测试模式开 / 关) ---


def _organize_one(root: Path, tmp_path: Path) -> Path:
    source = tmp_path / "incoming" / "X-1.mp4"
    source.parent.mkdir(exist_ok=True)
    source.write_bytes(b"v" * 100)
    target_dir = root / "X-1"
    result = execute_organize.sync(
        source=source, target_dir=target_dir, target_stem="X-1", mode=MoveMode.MOVE, library_root=root
    )
    assert result.dest is not None
    nfo = target_dir / "X-1.nfo"
    poster = target_dir / "poster.jpg"
    with output_owner(metadata_id=1, media_file_id=2, number="X-1"):
        fsops.create(nfo, lambda: nfo.write_text("<movie/>"), library_root=root, kind=OutputKind.NFO)
        fsops.create(poster, lambda: poster.write_bytes(b"jpg"), library_root=root, kind=OutputKind.POSTER)
    link = root / "links" / "X-1.strm"
    link.parent.mkdir()
    create_video_link.sync(result.dest, link, LinkMode.STRM)
    return source


@pytest.mark.parametrize("test_mode", [False, True])
def test_organize_one_film_is_fully_recorded(store: OutputsStore, root: Path, tmp_path: Path, test_mode: bool) -> None:
    journal = ChangeJournal(tmp_path / "_journal" / "journal.jsonl")
    journal.set_active(test_mode)
    previous = set_journal(journal)
    try:
        source = _organize_one(root, tmp_path)
        rows = {Path(r["path"]).name: r for r in current(store)}
        assert rows["X-1.mp4"]["action"] == "move_in" and rows["X-1.mp4"]["from_path"] == str(source)
        assert {"X-1.nfo", "poster.jpg", "X-1.strm"} <= set(rows)
        assert rows[source.name]["action"] in {"move_out", "move_in"}
        for name in ("X-1.mp4", "X-1.nfo", "poster.jpg"):
            row = rows[name]
            real = Path(row["path"])
            assert row["size"] == real.stat().st_size and row["test_mode"] == int(test_mode)
            assert check_row({**row, "content": None}).status is CheckStatus.OK
        assert rows["X-1.strm"]["kind"] == "strm" and rows["X-1.nfo"]["metadata_id"] == 1
        if test_mode:
            assert rows["X-1.nfo"]["journal_seq"] is not None

        # 再整理一次 (重写 NFO): 旧行被新行取代, 同一路径仍只有一条当前行.
        nfo = root / "X-1" / "X-1.nfo"
        fsops.create(nfo, lambda: nfo.write_text("<movie>v2</movie>"), library_root=root, kind=OutputKind.NFO)
        paths = [r["path"] for r in current(store)]
        assert len(paths) == len({output_key(p) for p in paths})
        assert next(r for r in current(store) if r["path"] == str(nfo))["action"] == "replace"
        all_rows, _ = store.list_rows(OutputQuery(include_history=True), limit=500)
        assert sum(1 for r in all_rows if r["path"] == str(nfo)) == 2
    finally:
        set_journal(previous)


def test_undo_appends_undone_rows_and_keeps_manifest_matching_disk(
    store: OutputsStore, root: Path, tmp_path: Path, test_mode_journal: ChangeJournal
) -> None:
    source = _organize_one(root, tmp_path)
    assert source.exists() is False
    for entry in reversed(test_mode_journal.effective_entries()):
        undo_fs_entry(entry)
    rows = {Path(r["path"]).name: r for r in current(store)}
    assert rows["X-1.nfo"]["action"] == "undone" and rows["poster.jpg"]["action"] == "undone"
    assert rows["X-1.mp4"]["action"] == "undone" and rows["X-1.mp4"]["note"] == "测试模式撤回"
    assert source.exists()
    # 清单与磁盘一致: 没有「应有东西」的行了, 而磁盘上这些产物确实都不在.
    assert all(r["action"] == "undone" or r["action"] == "move_out" or r["action"] == "remove" for r in current(store))
    assert not (root / "X-1" / "X-1.nfo").exists()
    present, _ = store.list_rows(OutputQuery(present_only=True))
    assert present == []


# --- 写清单失败不挡写盘 ---


def test_locked_database_does_not_block_writing(store: OutputsStore, root: Path) -> None:
    first = root / "first.nfo"
    fsops.create(first, lambda: first.write_text("x"), library_root=root)
    assert store.path is not None
    blocker = sqlite3.connect(store.path, isolation_level=None)
    blocker.execute("BEGIN EXCLUSIVE")
    try:
        second = root / "second.nfo"
        fsops.create(second, lambda: second.write_text("y"), library_root=root)
        moved = root / "moved.nfo"
        fsops.move(second, moved, library_root=root)
    finally:
        blocker.execute("ROLLBACK")
        blocker.close()
    assert moved.read_text() == "y"
    assert store.unrecorded == 2  # create 与 move 各记不进一次 (一次动作一个事务)
    assert store.unrecorded_path is not None
    assert len(store.unrecorded_path.read_text(encoding="utf-8").splitlines()) == 2
    assert OutputsStore(store.path).unrecorded == 2  # 重启后备忘行还在, 次数不丢
    assert [r["path"] for r in current(store)] == [str(first)]  # 锁解开前没有半条记录


def test_unrecorded_count_shows_in_summary_after_recovering(store: OutputsStore, root: Path) -> None:
    store.note_failure(root / "x", "write", RuntimeError("boom"))
    nfo = root / "a.nfo"
    fsops.create(nfo, lambda: nfo.write_text("x"), library_root=root)
    assert store.unrecorded == 1 and store.summary()["current"] == 1


# --- 核对四种情形 ---


def test_check_reports_ok_missing_modified_replaced(store: OutputsStore, root: Path) -> None:
    folder = root / "X-1"
    folder.mkdir()
    nfo, poster, fanart, keep = folder / "X-1.nfo", folder / "poster.jpg", folder / "fanart.jpg", folder / "keep.jpg"
    original = "<movie>\n  <title>Old</title>\n  <plot>keep</plot>\n</movie>\n"
    fsops.create(nfo, lambda: nfo.write_text(original, encoding="utf-8"), library_root=root, kind=OutputKind.NFO)
    for image in (poster, fanart, keep):
        fsops.create(image, lambda image=image: image.write_bytes(b"jpg-" + image.name.encode()), library_root=root)

    nfo.write_text(original.replace("Old", "New"), encoding="utf-8")  # 被改了 (例如 Emby 的 NFO 保存器)
    poster.unlink()  # 丢了
    fanart.unlink()
    target = folder / "other.dat"
    target.write_bytes(b"x")
    try:
        fanart.symlink_to(target)  # 被换成链接
        linked = True
    except OSError:
        linked = False

    results = {
        Path(r["path"]).name: out
        for r, out in check_batch(
            store.checkable(OutputQuery(), after_id=0, limit=500), max_per_second=1000, reachable={}
        )
    }
    assert results["keep.jpg"].status is CheckStatus.OK
    assert results["poster.jpg"].status is CheckStatus.MISSING
    assert results["X-1.nfo"].status is CheckStatus.MODIFIED
    detail = results["X-1.nfo"].detail
    assert detail is not None and "Old" in detail and "New" in detail
    if linked:
        assert results["fanart.jpg"].status is CheckStatus.REPLACED
    else:
        assert results["fanart.jpg"].status is CheckStatus.MISSING


def test_check_big_file_compares_size_and_mtime_only(
    store: OutputsStore, root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("amane.library.outputs.HASH_LIMIT_BYTES", 10)
    video = root / "v.mp4"
    fsops.create(video, lambda: video.write_bytes(b"0123456789abcdef"), library_root=root)
    (row,) = store.checkable(OutputQuery(), after_id=0, limit=10)
    assert row["sha256"] is None
    assert check_row(row).status is CheckStatus.OK
    os.utime(video, ns=(row["mtime_ns"] + 60_000_000_000, row["mtime_ns"] + 60_000_000_000))
    assert check_row(row).status is CheckStatus.MODIFIED
    os.utime(video, ns=(row["mtime_ns"] + 1_000_000_000, row["mtime_ns"] + 1_000_000_000))
    assert check_row(row).status is CheckStatus.OK  # 在容差之内
    video.write_bytes(b"short")
    assert check_row(row).status is CheckStatus.MODIFIED


def test_check_unreachable_root_is_not_reported_as_missing(store: OutputsStore, root: Path) -> None:
    nfo = root / "a.nfo"
    fsops.create(nfo, lambda: nfo.write_text("x"), library_root=root)
    shutil.rmtree(root)  # NAS 掉线: 整个库根都读不到
    (row,) = store.checkable(OutputQuery(), after_id=0, limit=10)
    ((_, outcome),) = check_batch([row], max_per_second=100, reachable={})
    assert outcome.status is CheckStatus.UNREADABLE


def test_check_is_rate_limited_and_never_writes(store: OutputsStore, root: Path) -> None:
    for i in range(5):
        path = root / f"{i}.nfo"
        fsops.create(path, lambda path=path: path.write_text("x"), library_root=root)
    rows = store.checkable(OutputQuery(), after_id=0, limit=10)
    now = [0.0]
    sleeps: list[float] = []

    def sleep(seconds: float) -> None:
        sleeps.append(seconds)
        now[0] += seconds

    before = {p.name: (p.stat().st_mtime_ns, p.read_bytes()) for p in root.glob("*.nfo")}
    check_batch(rows, max_per_second=10, reachable={}, sleep=sleep, clock=lambda: now[0])
    assert len(sleeps) == 4 and all(abs(s - 0.1) < 1e-9 for s in sleeps)  # 同一时刻只读一个, 相邻两次至少隔 0.1 秒
    assert before == {p.name: (p.stat().st_mtime_ns, p.read_bytes()) for p in root.glob("*.nfo")}


def test_check_skips_rows_that_say_nothing_should_be_there(store: OutputsStore, root: Path) -> None:
    nfo = root / "a.nfo"
    fsops.create(nfo, lambda: nfo.write_text("x"), library_root=root)
    fsops.remove(nfo, library_root=root)
    assert store.checkable(OutputQuery(), after_id=0, limit=10) == []


def test_check_results_are_saved_and_filterable(store: OutputsStore, root: Path) -> None:
    good, bad = root / "good.nfo", root / "bad.nfo"
    for path in (good, bad):
        fsops.create(path, lambda path=path: path.write_text("x"), library_root=root)
    bad.write_text("changed!")
    rows = store.checkable(OutputQuery(), after_id=0, limit=10)
    store.save_check(
        [
            (r["id"], "2026-12-13T00:00:00", 9, o.status.value, o.detail)
            for r, o in check_batch(rows, max_per_second=1000, reachable={})
        ]
    )
    problems, total = store.list_rows(OutputQuery(check_status="problem"))
    assert total == 1 and problems[0]["path"] == str(bad) and problems[0]["check_status"] == "modified"
    assert store.summary()["check_counts"] == {"ok": 1, "modified": 1}


def test_text_diff_summarizes_changes() -> None:
    text = text_diff(b"a\nb\nc\n", b"a\nB\nc\nd\n")
    assert text.startswith("增 2 行 / 删 1 行") and "-b" in text and "+B" in text


# --- 第 1 轮审核: 撤回按磁盘实况 (必修 1) ---


def undo_all(journal: ChangeJournal) -> None:
    entries = journal.effective_entries()
    original_at = plan_undo(entries)
    for entry in reversed(entries):
        undo_fs_entry(entry, original_at.get(entry.seq))


def present_by_path(store: OutputsStore, root: Path) -> dict[str, dict]:
    rows, _ = store.list_rows(OutputQuery(present_only=True), limit=500)
    return {str(Path(r["path"]).relative_to(root)).replace("\\", "/"): r for r in rows}


def test_undo_restores_manifest_for_removed_pre_existing_output(
    store: OutputsStore, root: Path, test_mode_journal: ChangeJournal
) -> None:
    """场景 1: 测试模式关着时写的 NFO, 开着测试模式删除、再撤回: 磁盘上的 NFO 回来了, 清单当前行不能是 undone."""
    nfo = root / "a.nfo"
    test_mode_journal.set_active(False)
    fsops.create(nfo, lambda: nfo.write_text("real"), library_root=root)
    test_mode_journal.set_active(True)
    fsops.remove(nfo, library_root=root)
    assert current(store)[0]["action"] == "remove"

    undo_all(test_mode_journal)

    assert nfo.read_text() == "real"
    row = present_by_path(store, root)["a.nfo"]
    assert row["action"] == "create" and row["note"] == UNDO_RESTORE_NOTE and row["has_content"]
    assert store.content_of(row["id"]) == b"real"
    assert check_row(store.checkable(OutputQuery(), after_id=0, limit=5)[0]).status is CheckStatus.OK


def test_undo_restores_manifest_when_overwrite_is_undone(
    store: OutputsStore, root: Path, test_mode_journal: ChangeJournal
) -> None:
    """场景 2: 关着时 create、开着时 create 覆盖, 撤回后旧产物回来: 当前行恢复成旧产物 (不是 undone)."""
    nfo = root / "a.nfo"
    test_mode_journal.set_active(False)
    fsops.create(nfo, lambda: nfo.write_text("real"), library_root=root)
    test_mode_journal.set_active(True)
    fsops.create(nfo, lambda: nfo.write_text("changed by test mode"), library_root=root)
    assert current(store)[0]["action"] == "replace"

    undo_all(test_mode_journal)

    assert nfo.read_text() == "real"
    row = present_by_path(store, root)["a.nfo"]
    assert row["note"] == UNDO_RESTORE_NOTE and row["size"] == len("real") and row["test_mode"] == 0
    assert check_row(store.checkable(OutputQuery(), after_id=0, limit=5)[0]).status is CheckStatus.OK


def test_undo_of_removed_directory_restores_children_rows(
    store: OutputsStore, root: Path, test_mode_journal: ChangeJournal
) -> None:
    """场景 3: 测试模式 remove_tree(film) 再撤回: 目录行不再是 remove, 子文件 a.nfo 回到磁盘且行恢复."""
    film = root / "film"
    film.mkdir()
    nfo = film / "a.nfo"
    test_mode_journal.set_active(False)
    fsops.create(nfo, lambda: nfo.write_text("real"), library_root=root)
    test_mode_journal.set_active(True)
    fsops.remove_tree(film, library_root=root)
    rows = by_path(store, root)
    assert rows["film/a.nfo"]["action"] == "remove"

    undo_all(test_mode_journal)

    assert nfo.read_text() == "real"
    rows = by_path(store, root)
    assert rows["film/a.nfo"]["action"] == "create" and rows["film/a.nfo"]["note"] == UNDO_RESTORE_NOTE
    assert rows["film"]["action"] == "undone"
    assert list(present_by_path(store, root)) == ["film/a.nfo"]


def test_undo_of_moved_directory_settles_both_sides(
    store: OutputsStore, root: Path, test_mode_journal: ChangeJournal
) -> None:
    """场景 4: 测试模式 film -> film2 整目录挪动再撤回: film2/a.nfo 记 undone, film/a.nfo 恢复成撤回前的成果."""
    film = root / "film"
    film.mkdir()
    nfo = film / "a.nfo"
    test_mode_journal.set_active(False)
    fsops.create(nfo, lambda: nfo.write_text("real"), library_root=root)
    test_mode_journal.set_active(True)
    fsops.move(film, root / "film2", library_root=root)
    rows = by_path(store, root)
    assert rows["film/a.nfo"]["action"] == "move_out" and rows["film2/a.nfo"]["action"] == "move_in"

    undo_all(test_mode_journal)

    assert nfo.read_text() == "real" and not (root / "film2").exists()
    rows = by_path(store, root)
    assert rows["film2/a.nfo"]["action"] == "undone"
    assert rows["film/a.nfo"]["action"] == "create" and rows["film/a.nfo"]["note"] == UNDO_RESTORE_NOTE
    assert list(present_by_path(store, root)) == ["film/a.nfo"]
    assert check_row(present_by_path(store, root)["film/a.nfo"]).status is CheckStatus.OK


def test_undo_does_not_restore_when_disk_content_differs(
    store: OutputsStore, root: Path, test_mode_journal: ChangeJournal
) -> None:
    """放回的东西与任何历史产物的指纹都对不上 (例如用户自己的文件): 记 undone, 不冒认成 amane 的成果."""
    nfo = root / "a.nfo"
    nfo.write_text("user's own file")
    test_mode_journal.set_active(True)
    fsops.create(nfo, lambda: nfo.write_text("amane wrote this"), library_root=root)

    undo_all(test_mode_journal)

    assert nfo.read_text() == "user's own file"
    assert current(store)[0]["action"] == "undone"
    assert present_by_path(store, root) == {}


# --- 第 1 轮审核: 核对遇到「路径不存在」先重探库根 (必修 2) ---


def test_check_root_vanishing_mid_run_is_unreadable_not_missing(store: OutputsStore, root: Path) -> None:
    """先可达后掉线: 第一次探测缓存了「可达」, 之后库根没了 (Windows 网络路径断开就是 FileNotFoundError), 后面的行不能报丢了."""
    paths = [root / f"{i}.nfo" for i in range(3)]
    for path in paths:
        fsops.create(path, lambda path=path: path.write_text("x"), library_root=root)
    first, second, third = store.checkable(OutputQuery(), after_id=0, limit=10)
    reachable: dict[str, bool] = {}
    ((_, ok),) = check_batch([first], max_per_second=1000, reachable=reachable)
    assert ok.status is CheckStatus.OK and reachable == {str(root): True}

    shutil.rmtree(root)  # 中途掉线

    results = check_batch([second, third], max_per_second=1000, reachable=reachable)
    assert [o.status for _, o in results] == [CheckStatus.UNREADABLE, CheckStatus.UNREADABLE]
    assert reachable[str(root)] is False  # 缓存里把这个根标成不可达, 第三行没再读盘


def test_check_row_without_library_root_probes_path_anchor(
    store: OutputsStore, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """行没有库根 (无库根的 strm / 软链、.nfo.bak): 路径不存在时探路径的盘符根 / UNC 共享根, 探不到记 unreadable."""
    link = tmp_path / "links" / "X-1.strm"
    link.parent.mkdir()
    fsops.create(link, lambda: link.write_text("http://x/1"), kind=OutputKind.STRM)  # 没传 library_root
    (row,) = store.checkable(OutputQuery(), after_id=0, limit=5)
    assert row["library_root"] is None
    link.unlink()

    assert check_row(row).status is CheckStatus.MISSING  # 盘符根读得到: 确实丢了

    anchor = Path(row["path"]).anchor
    real = outputs_check_module._probe_dir
    monkeypatch.setattr(outputs_check_module, "_probe_dir", lambda path: False if path == anchor else real(path))
    reachable: dict[str, bool] = {}
    outcome = check_row(row, reachable)
    assert outcome.status is CheckStatus.UNREADABLE and reachable == {anchor: False}
    ((_, via_batch),) = check_batch([row], max_per_second=1000, reachable={})
    assert via_batch.status is CheckStatus.UNREADABLE


def test_strm_check_detail_never_shows_content(store: OutputsStore, root: Path) -> None:
    """strm 原文可能带签名 / 令牌: 差异摘要只给增删行数."""
    link = root / "X-1.strm"
    fsops.create(link, lambda: link.write_text("http://nas/x.mp4?sign=OLDSECRET"), library_root=root)
    link.write_text("http://nas/x.mp4?sign=NEWSECRET\nextra")
    (row,) = store.checkable(OutputQuery(), after_id=0, limit=5)
    detail = check_row(row).detail or ""
    assert "SECRET" not in detail and "增" in detail
    assert "SECRET" not in text_diff(b"a?sign=OLDSECRET", b"a?sign=NEWSECRET", counts_only=True)


# --- 第 1 轮审核: 按目录查子行区分大小写 (必修 3) ---


def test_current_under_filters_case_exactly(store: OutputsStore) -> None:
    """SQLite 的 LIKE 对 ASCII 不分大小写: /lib/Film 与 /lib/film 在 Linux 上是两个目录, 子行查询不能混."""
    sep = os.sep
    keys = [
        sep.join(("", "lib", "Film", "a.nfo")),
        sep.join(("", "lib", "film", "b.nfo")),
        sep.join(("", "lib", "Film2", "c")),
    ]
    store.append(
        [
            {
                "at": "2026-12-13T00:00:00.000+00:00",
                "path": key,
                "path_key": key,
                "kind": "nfo",
                "action": "create",
                "code_version": "t",
                "test_mode": 0,
            }
            for key in keys
        ]
    )
    assert [r["path_key"] for r in store.current_under(sep.join(("", "lib", "Film")))] == [keys[0]]
    assert [r["path_key"] for r in store.current_under(sep.join(("", "lib", "film")))] == [keys[1]]


def test_relative_rejects_paths_outside_base() -> None:
    sep = os.sep
    base = sep.join(("", "lib", "Film"))
    assert outputs_module._relative(base + sep + "a" + sep + "b.nfo", base) == "a" + sep + "b.nfo"
    if sys.platform != "win32":  # Windows 上大小写不分, relpath 本就当作同一个目录
        assert outputs_module._relative(sep.join(("", "lib", "film", "b.nfo")), base) is None
    assert outputs_module._relative(sep.join(("", "other", "b.nfo")), base) is None
    assert outputs_module._relative(sep.join(("", "lib")), base) is None


@pytest.mark.skipif(sys.platform == "win32", reason="只有区分大小写的文件系统上 Film 与 film 才是两个目录")
def test_moving_directory_leaves_same_name_other_case_directory_alone(store: OutputsStore, root: Path) -> None:
    for name in ("Film", "film"):
        folder = root / name
        folder.mkdir()
        nfo = folder / "a.nfo"
        fsops.create(nfo, lambda nfo=nfo, name=name: nfo.write_text(name), library_root=root)
    fsops.move(root / "Film", root / "Moved", library_root=root)
    rows = by_path(store, root)
    assert rows["Film/a.nfo"]["action"] == "move_out" and rows["Moved/a.nfo"]["action"] == "move_in"
    assert rows["film/a.nfo"]["action"] == "create"
    assert not any(key.startswith("Moved") and "film" in key for key in rows)


# --- 第 1 轮审核: 建议 ---


def test_move_into_trash_does_not_read_the_moved_file(
    store: OutputsStore, root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """建议 1: 目标在回收目录 / 存放处时只 lstat 判断是不是目录, 不给挪进去的旧文件算哈希."""
    big = root / "big.mp4"
    big.write_bytes(b"x" * 1000)
    real = outputs_module.take_print
    seen: list[str] = []

    def spy(path: Path, kind: OutputKind | str) -> object:
        seen.append(str(path))
        return real(path, kind)

    monkeypatch.setattr(outputs_module, "take_print", spy)
    bin_dir = root / TRASH_DIRNAME / "batch"
    bin_dir.mkdir(parents=True)
    fsops.move(big, bin_dir / "big.mp4", library_root=root)
    assert not any(TRASH_DIRNAME in p for p in seen)
    (row,) = current(store)
    assert row["path"] == str(big) and row["action"] == "remove" and row["to_path"] == str(bin_dir / "big.mp4")


def test_remove_tree_records_children_without_reading_trash(store: OutputsStore, root: Path) -> None:
    folder = root / "film"
    folder.mkdir()
    nfo = folder / "a.nfo"
    fsops.create(nfo, lambda: nfo.write_text("x"), library_root=root)
    fsops.remove_tree(folder, library_root=root)
    rows = by_path(store, root)
    assert rows["film/a.nfo"]["action"] == "remove" and TRASH_DIRNAME in rows["film/a.nfo"]["to_path"]
    assert not any(TRASH_DIRNAME in r["path"] for r in current(store))


def test_note_failure_from_many_threads_keeps_memo_in_step_with_count(store: OutputsStore, root: Path) -> None:
    """建议 4: 备忘行在锁内追加, 多线程同时失败时行数与计数一致."""

    assert store.path is not None
    store.path.parent.mkdir(parents=True, exist_ok=True)

    def fail(i: int) -> None:
        for j in range(10):
            store.note_failure(root / f"{i}-{j}", "write", RuntimeError("boom"))

    threads = [threading.Thread(target=fail, args=(i,)) for i in range(8)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert store.unrecorded == 80
    assert store.unrecorded_path is not None
    assert len(store.unrecorded_path.read_text(encoding="utf-8").splitlines()) == 80


def test_locked_database_short_circuits_following_writes(store: OutputsStore, root: Path) -> None:
    """建议 4: 外部进程锁住 outputs.db 撞上超时后, 一段时间内的写入直接放弃 (照样计数进备忘), 不再每次白等."""
    now = [100.0]
    store._clock = lambda: now[0]
    first = root / "first.nfo"
    fsops.create(first, lambda: first.write_text("x"), library_root=root)
    assert store.path is not None
    blocker = sqlite3.connect(store.path, isolation_level=None)
    blocker.execute("BEGIN EXCLUSIVE")
    try:
        second = root / "second.nfo"
        fsops.create(second, lambda: second.write_text("y"), library_root=root)  # 等满超时后失败, 开始短路
        assert store.unrecorded == 1
        blocker.execute("ROLLBACK")  # 锁已经解开, 但短路期间仍不写
        third = root / "third.nfo"
        fsops.create(third, lambda: third.write_text("z"), library_root=root)
        assert store.unrecorded == 2
        with pytest.raises(DatabaseUnavailable):
            store.append(
                [{"at": "t", "path": "p", "path_key": "p", "kind": "nfo", "action": "create", "code_version": "v"}]
            )
        now[0] += 60
        fourth = root / "fourth.nfo"
        fsops.create(fourth, lambda: fourth.write_text("w"), library_root=root)
        assert store.unrecorded == 2
    finally:
        blocker.close()
    assert {Path(r["path"]).name for r in current(store)} == {"first.nfo", "fourth.nfo"}


def test_disabled_store_reads_are_empty_not_errors() -> None:
    """建议 7: 清单未启用 (OutputsStore(None)) 时 list_rows / summary / current_under 返回空, 不抛 AssertionError."""
    disabled = OutputsStore(None)
    assert disabled.list_rows(OutputQuery()) == ([], 0)
    assert disabled.summary()["enabled"] is False
    assert disabled.current_under("x") == [] and disabled.history_of("x") == []
    assert disabled.checkable(OutputQuery(), after_id=0, limit=5) == []


# --- 第 1 轮审核: 归属上下文 (建议 8) ---


def test_owned_by_replaces_outer_owner_instead_of_merging(store: OutputsStore, root: Path) -> None:
    """未绑定元数据的文件 (metadata_id 为空) 不能继承外层别的片的 metadata_id 与番号."""

    @owned_by(lambda path: OutputOwner(media_file_id=9))
    async def write(path: Path) -> None:
        fsops.create(path, lambda: path.write_text("x"), library_root=root)

    nfo = root / "a.nfo"
    with output_owner(metadata_id=5, number="OTHER-1", media_file_id=1):
        asyncio.run(write(nfo))
    (row,) = current(store)
    assert (row["metadata_id"], row["media_file_id"], row["number"]) == (None, 9, None)


def test_owned_by_falls_back_to_no_owner_when_lookup_raises(store: OutputsStore, root: Path) -> None:
    def boom(path: Path) -> OutputOwner:
        raise AttributeError("no such attribute")

    @owned_by(boom)
    async def write(path: Path) -> str:
        fsops.create(path, lambda: path.write_text("x"), library_root=root)
        return "done"

    nfo = root / "a.nfo"
    with output_owner(metadata_id=5, number="OTHER-1"):
        assert asyncio.run(write(nfo)) == "done"
    (row,) = current(store)
    assert (row["metadata_id"], row["number"]) == (None, None)


def test_move_in_row_inherits_owner_of_source_row_when_no_context(store: OutputsStore, root: Path) -> None:
    src, dest = root / "a.mp4", root / "b.mp4"
    with output_owner(metadata_id=4, media_file_id=8, number="X-4"):
        fsops.create(src, lambda: src.write_bytes(b"v"), library_root=root)
    fsops.move(src, dest, library_root=root)
    rows = by_path(store, root)
    assert (rows["b.mp4"]["metadata_id"], rows["b.mp4"]["media_file_id"], rows["b.mp4"]["number"]) == (4, 8, "X-4")


def test_move_out_row_uses_the_library_the_source_lies_in(store: OutputsStore, tmp_path: Path) -> None:
    """整理源侧 move_out 行按源路径所在的已登记库根记库 id 与库根, 不用目标库的."""
    lib_a, lib_b = tmp_path / "libA", tmp_path / "libB"
    lib_a.mkdir()
    lib_b.mkdir()
    store.register_libraries([(lib_a, 1), (lib_b, 2)])
    src, dest = lib_a / "v.mp4", lib_b / "v.mp4"
    src.write_bytes(b"v")
    with output_owner(library_id=2):
        fsops.move(src, dest, library_root=lib_b)
    rows = {Path(r["path"]).parent.name: r for r in current(store)}
    assert (rows["libA"]["library_id"], rows["libA"]["library_root"]) == (1, str(lib_a))
    assert (rows["libB"]["library_id"], rows["libB"]["library_root"]) == (2, str(lib_b))


def test_dir_children_keep_their_own_library_on_move(store: OutputsStore, tmp_path: Path) -> None:
    lib_a, lib_b = tmp_path / "libA", tmp_path / "libB"
    lib_a.mkdir()
    lib_b.mkdir()
    store.register_libraries([(lib_a, 1), (lib_b, 2)])
    folder = lib_a / "film"
    folder.mkdir()
    nfo = folder / "a.nfo"
    fsops.create(nfo, lambda: nfo.write_text("x"), library_root=lib_a)
    assert current(store)[0]["library_id"] == 1
    with output_owner(library_id=2):
        fsops.move(folder, lib_b / "film", library_root=lib_b)
    rows = {str(Path(r["path"]).relative_to(tmp_path)).replace("\\", "/"): r for r in current(store)}
    assert rows["libA/film/a.nfo"]["library_id"] == 1 and rows["libB/film/a.nfo"]["library_id"] == 1


def test_half_done_move_in_test_mode_records_destination(
    store: OutputsStore, root: Path, test_mode_journal: ChangeJournal
) -> None:
    """测试模式下半成功挪动 (跨卷复制完、删源失败): 目标按实况记 move_in 并带账本序号与「半成功」备注."""
    src, dest = root / "a.mp4", root / "b.mp4"
    src.write_bytes(b"data")

    def copy_then_fail(source: Path, target: Path) -> None:
        shutil.copyfile(source, target)
        raise OSError("cannot delete source")

    with pytest.raises(OSError):
        fsops.move(src, dest, library_root=root, mover=copy_then_fail)
    (row,) = current(store)
    assert row["path"] == str(dest) and row["action"] == "move_in" and "半成功" in row["note"]
    assert row["test_mode"] == 1 and row["journal_seq"] is not None


# --- 第 2 轮审核: 撤回不白读文件、不对文件查子行 ---


def test_undo_without_matching_history_does_not_fingerprint_restored_file(
    store: OutputsStore, root: Path, test_mode_journal: ChangeJournal, monkeypatch: pytest.MonkeyPatch
) -> None:
    """旧库里本来就有的文件 (清单没记过它写出) 被测试模式挪走、再撤回放回来: 历史里没有可匹配的行, 不给它算指纹, 结果仍是 undone."""
    original = root / "old.nfo"
    original.write_text("mdcx original")
    moved = root / "new" / "old.nfo"
    moved.parent.mkdir()
    fsops.move(original, moved, library_root=root)

    seen: list[str] = []
    real = outputs_module.take_print

    def spy(path: Path, kind: OutputKind | str) -> object:
        seen.append(str(path))
        return real(path, kind)

    children_queries: list[str] = []
    real_under = store.current_under

    def under_spy(key: str) -> list[dict]:
        children_queries.append(key)
        return real_under(key)

    monkeypatch.setattr(outputs_module, "take_print", spy)
    monkeypatch.setattr(store, "current_under", under_spy)
    undo_all(test_mode_journal)

    assert original.read_text() == "mdcx original"
    assert seen == []  # 放回来的文件与挪走后的路径都没被读
    assert children_queries == []  # 文件路径不查子行
    rows = by_path(store, root)
    assert rows["old.nfo"]["action"] == "undone" and rows["new/old.nfo"]["action"] == "undone"


def test_undo_still_fingerprints_when_history_has_a_candidate(
    store: OutputsStore, root: Path, test_mode_journal: ChangeJournal, monkeypatch: pytest.MonkeyPatch
) -> None:
    """有可匹配的历史行时照常算指纹 (场景 1 的守卫: 优化不能把恢复行丢了)."""
    nfo = root / "a.nfo"
    test_mode_journal.set_active(False)
    fsops.create(nfo, lambda: nfo.write_text("real"), library_root=root)
    test_mode_journal.set_active(True)
    fsops.remove(nfo, library_root=root)
    seen: list[str] = []
    real = outputs_module.take_print
    monkeypatch.setattr(outputs_module, "take_print", lambda p, k: (seen.append(str(p)), real(p, k))[1])
    undo_all(test_mode_journal)
    assert str(nfo) in seen
    assert present_by_path(store, root)["a.nfo"]["note"] == UNDO_RESTORE_NOTE


# --- (fork) 扫描登记的文件没有番号: 清单行取影片的番号 ---


def test_row_takes_the_film_number_when_the_file_has_none(store: OutputsStore, root: Path) -> None:
    store.number_source = {5: "ZZN-001"}.get
    nfo = root / "x.nfo"
    nfo.write_text("<movie/>", encoding="utf-8")
    scanned = SimpleNamespace(id=3, metadata_id=5, library_id=1, number=None)

    async def rewrite() -> None:
        record_write(nfo, existed=True)

    asyncio.run(owned_by(lambda: owner_of_media(scanned))(rewrite)())

    assert [r["number"] for r in current(store)] == ["ZZN-001"]


@pytest.mark.asyncio
async def test_existing_rows_without_a_number_are_filled_from_the_film(
    store: OutputsStore, root: Path, tmp_path: Path, repo: Repository
) -> None:
    film = await repo.upsert_metadata(number="ZZN-002")
    for name, metadata_id in (("a.nfo", film.id), ("b.nfo", 999999), ("c.nfo", None)):
        (root / name).write_text("<movie/>", encoding="utf-8")
        with output_owner(metadata_id=metadata_id):
            record_write(root / name)
    assert [r["number"] for r in current(store)] == [None, None, None]  # 以前写下的样子

    assert store.fill_missing_numbers(tmp_path / "amane.db") == 1
    assert [r["number"] for r in current(store)] == ["ZZN-002", None, None]
    assert store.fill_missing_numbers(tmp_path / "amane.db") == 0


@pytest.mark.asyncio
async def test_number_backfill_reads_the_main_db_once_however_many_films(
    store: OutputsStore, root: Path, tmp_path: Path, repo: Repository, monkeypatch: pytest.MonkeyPatch
) -> None:
    films = [await repo.upsert_metadata(number=f"ZZN-{n:03}") for n in (11, 12, 13)]
    for i, metadata_id in enumerate([f.id for f in films] + [999998, 999999]):
        (root / f"{i}.nfo").write_text("<movie/>", encoding="utf-8")
        with output_owner(metadata_id=metadata_id):
            record_write(root / f"{i}.nfo")
    opened: list[str] = []
    real = sqlite3.connect
    monkeypatch.setattr(
        outputs_module.sqlite3, "connect", lambda db, *a, **k: (opened.append(str(db)), real(db, *a, **k))[1]
    )
    monkeypatch.setattr(outputs_module, "NUMBER_FILL_BATCH", 2)  # 分批写也要补全

    assert store.fill_missing_numbers(tmp_path / "amane.db") == 3
    assert [r["number"] for r in current(store)] == ["ZZN-011", "ZZN-012", "ZZN-013", None, None]
    assert len([db for db in opened if "amane.db" in db]) == 1
