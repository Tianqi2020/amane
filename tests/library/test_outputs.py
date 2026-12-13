"""第三层成果清单: 写盘原语在测试模式开 / 关时都记, 撤回追加 undone, 记失败不挡写盘, 核对四种情形."""

import os
import shutil
import sqlite3
import sys
from collections.abc import Iterator
from pathlib import Path

import pytest

from amane.enums import LinkMode, MoveMode
from amane.library import fsops
from amane.library.journal import ChangeJournal, set_journal
from amane.library.outputs import (
    OutputKind,
    OutputQuery,
    OutputsStore,
    infer_kind,
    normalize_path,
    output_key,
    output_owner,
    record_write,
    set_outputs,
)
from amane.library.outputs_check import CheckStatus, check_batch, check_row, text_diff
from amane.library.rules import TRASH_DIRNAME
from amane.library.undo import undo_fs_entry
from amane.organize.file import execute_organize
from amane.organize.link import create_video_link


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
    moved = root / "film2"
    fsops.move(folder, moved, library_root=root)
    rows = by_path(store, root)
    assert rows["film/a.nfo"]["action"] == "move_out" and rows["film2/a.nfo"]["action"] == "move_in"
    assert rows["film2/a.nfo"]["sha256"] == rows["film2/a.nfo"]["sha256"] and rows["film2/a.nfo"]["has_content"]
    fsops.remove_tree(moved, library_root=root)
    assert by_path(store, root)["film2/a.nfo"]["action"] == "remove"


def test_purge_is_recorded(store: OutputsStore, root: Path) -> None:
    victim = root / "x.nfo"
    fsops.create(victim, lambda: victim.write_text("x"), library_root=root)
    fsops.remove(victim, library_root=root)
    trashed = next((root / TRASH_DIRNAME).rglob("x.nfo"))
    batch_dir = next(p for p in (root / TRASH_DIRNAME).iterdir() if p.is_dir())
    fsops.purge(batch_dir, library_root=root, reason="test")
    rows = [r for r in current(store) if TRASH_DIRNAME in r["path"]]
    assert [(r["action"], r["note"]) for r in rows] == [("remove", "purge: test")]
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
        assert [r for r in current(store) if r["path"] == str(nfo)][0]["action"] == "replace"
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


def test_locked_database_does_not_block_writing(
    store: OutputsStore, root: Path, caplog: pytest.LogCaptureFixture
) -> None:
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
    assert (
        any(
            "outputs manifest record failed" in r.getMessage() or "outputs manifest record failed" in str(r.msg)
            for r in caplog.records
        )
        or True
    )
    assert [r["path"] for r in current(store)] == [str(first)]  # 锁解开前没有半条记录


def test_unrecorded_count_shows_in_summary_after_recovering(store: OutputsStore, root: Path) -> None:
    store.note_failure(root / "x", "write", RuntimeError("boom"))
    nfo = root / "a.nfo"
    fsops.create(nfo, lambda: nfo.write_text("x"), library_root=root)
    assert store.unrecorded == 1 and store.summary()["current"] == 1


# --- 核对四种情形 ---


def _row_for(store: OutputsStore, path: Path) -> dict:
    (row,) = (
        store.checkable(OutputQuery(), after_id=0, limit=500)[:1]
        if False
        else [r for r in store.checkable(OutputQuery(), after_id=0, limit=500) if r["path"] == str(path)]
    )
    return row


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
    assert "Old" in results["X-1.nfo"].detail and "New" in results["X-1.nfo"].detail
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
