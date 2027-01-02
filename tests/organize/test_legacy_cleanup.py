"""清除整理后留下的旧文件: 判定 (只读) 与执行 (挪进回收目录, 可还原, 旧 NFO 留底)."""

from __future__ import annotations

import json
import os
import sys
from datetime import UTC, datetime, timedelta
from io import BytesIO
from pathlib import Path

import pytest
from PIL import Image

from amane.db.models import Metadata
from amane.library import (
    TRASH_DIRNAME,
    RestoreItem,
    RestoreOutcome,
    TrashBatch,
    TrashBatchKind,
    list_image_trash,
    restore_from_trash,
)
from amane.library.journal import ChangeJournal
from amane.library.undo import UndoStatus, undo_fs_entry
from amane.organize.legacy_assets import UNREAD_TITLES, find_legacy_assets, snapshot_titles
from amane.organize.legacy_cleanup import (
    FilmInputs,
    LegacyFile,
    LegacyKind,
    LegacySkipReason,
    _prune_dir,
    classify_name,
    execute_film,
    other_version_present,
    plan_film,
    retain_nfo,
)
from amane.utils.path import path_key
from tests.helpers import make_junction, requires_symlink

ORGANIZED_AT = datetime.now(UTC)
OLD = (ORGANIZED_AT - timedelta(days=30)).timestamp()
NEW = (ORGANIZED_AT + timedelta(days=1)).timestamp()


def _write(path: Path, content: bytes = b"old", *, mtime: float = OLD) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(content)
    os.utime(path, (mtime, mtime))
    return path


def _inputs(root: Path, source_dir: Path, *, stem: str = "AARM-165", number: str = "AARM-165", **kw) -> FilmInputs:
    dest = root / "out" / number / f"{number}.mp4"
    dest.parent.mkdir(parents=True, exist_ok=True)
    if not dest.exists():
        dest.write_bytes(b"video")
    defaults: dict = {
        "history_id": 1,
        "media_file_id": 1,
        "metadata_id": 7,
        "number": number,
        "library_id": 1,
        "library_root": root,
        "source_video": source_dir / f"{stem}.mp4",
        "dest_video": dest,
        "organized_at": ORGANIZED_AT,
        "known_titles": frozenset({stem.lower()}),
    }
    defaults.update(kw)
    return FilmInputs(**defaults)


def _names(items) -> list[str]:
    return sorted(item.path.name for item in items)


# --- 名字判定 ---


@pytest.mark.parametrize(
    ("name", "expected"),
    [
        ("AARM-165.nfo", (LegacyKind.NFO, True)),
        ("aarm-165.NFO", (LegacyKind.NFO, True)),
        ("AARM-165.nfo.bak", (LegacyKind.NFO, True)),
        ("AARM-165-poster.jpg", (LegacyKind.IMAGE, True)),
        ("AARM-165-thumb.JPG", (LegacyKind.IMAGE, True)),
        ("AARM-165-fanart.png", (LegacyKind.IMAGE, True)),
        ("AARM-165-landscape.webp", (LegacyKind.IMAGE, True)),
        ("AARM-165-trailer.mp4", (LegacyKind.TRAILER, True)),
        ("AARM-165-trailer.mkv", (LegacyKind.TRAILER, True)),
        ("AARM-165-320-10.bif", (LegacyKind.EMBY, True)),
        ("AARM-165-mediainfo.xml", (LegacyKind.EMBY, True)),
        ("poster.jpg", (LegacyKind.IMAGE, False)),
        ("folder.png", (LegacyKind.IMAGE, False)),
        ("trailer.mp4", (LegacyKind.TRAILER, False)),
        ("movie.nfo", (LegacyKind.NFO, False)),
        # 不是旧资源
        ("AARM-165.mp4", None),
        ("AARM-165.chs.srt", None),
        ("AARM-165-C.nfo", None),  # 另一个版本的名字
        ("AARM-165-C-poster.jpg", None),
        ("AARM-1650.nfo", None),
        ("AARM-165-trailer.txt", None),
        ("AARM-165-poster.gif", None),
        ("AARM-165-320.bif", None),
        ("notes.txt", None),
        ("trailer.txt", None),
        ("other.nfo", None),
    ],
)
def test_classify_name(name: str, expected: tuple[LegacyKind, bool] | None) -> None:
    assert classify_name(name, {"aarm-165"}) == expected


# --- 判定 ---


def _legacy_folder(root: Path, *, bare: bool = True) -> Path:
    """复现真实样子: 视频 + 字幕已移走, 剩 MDCx / Emby 旧文件."""
    d = root / "src" / "AARM-165"
    for name in (
        "AARM-165.nfo",
        "AARM-165-poster.jpg",
        "AARM-165-thumb.jpg",
        "AARM-165-fanart.jpg",
        "AARM-165-trailer.mp4",
        "AARM-165-320-10.bif",
        "AARM-165-mediainfo.xml",
    ):
        _write(d / name)
    _write(d / "extrafanart" / "fanart1.jpg")
    _write(d / "extrafanart" / "fanart2.jpg")
    if bare:
        for name in ("poster.jpg", "fanart.jpg", "thumb.jpg", "trailer.mp4", "movie.nfo"):
            _write(d / name)
    return d


def test_plan_claims_prefixed_and_bare_files_in_a_sole_title_directory(tmp_path: Path) -> None:
    root = tmp_path / "lib"
    d = _legacy_folder(root)
    plan = plan_film(_inputs(root, d))
    assert plan.film_skip is None
    assert _names(plan.files) == sorted(
        [
            "AARM-165.nfo",
            "AARM-165-poster.jpg",
            "AARM-165-thumb.jpg",
            "AARM-165-fanart.jpg",
            "AARM-165-trailer.mp4",
            "AARM-165-320-10.bif",
            "AARM-165-mediainfo.xml",
            "fanart1.jpg",
            "fanart2.jpg",
            "poster.jpg",
            "fanart.jpg",
            "thumb.jpg",
            "trailer.mp4",
            "movie.nfo",
        ]
    )
    kinds = {item.path.name: item.kind for item in plan.files}
    assert kinds["AARM-165-trailer.mp4"] is LegacyKind.TRAILER
    assert kinds["AARM-165-320-10.bif"] is LegacyKind.EMBY
    assert kinds["fanart1.jpg"] is LegacyKind.EXTRAFANART
    assert plan.skips == []
    assert plan.total_size == 14 * len(b"old")


def test_plan_shared_directory_only_claims_prefixed_files(tmp_path: Path) -> None:
    """同目录还有别的片: 无前缀的 poster.jpg / extrafanart\\ / movie.nfo 不认领, 带前缀的照旧."""
    root = tmp_path / "lib"
    d = _legacy_folder(root)
    _write(d / "BBBB-001.mp4", b"other video")
    plan = plan_film(_inputs(root, d, known_titles=frozenset({"aarm-165", "bbbb-001"})))
    assert "poster.jpg" not in _names(plan.files)
    assert "fanart1.jpg" not in _names(plan.files)
    assert "movie.nfo" not in _names(plan.files)
    assert "AARM-165-poster.jpg" in _names(plan.files)
    assert "AARM-165.nfo" in _names(plan.files)
    shared = {
        item.path.name for item in plan.skips if item.path is not None and item.reason is LegacySkipReason.SHARED_DIR
    }
    assert {"poster.jpg", "extrafanart", "movie.nfo", "trailer.mp4"} <= shared


def test_plan_uses_snapshot_so_a_later_film_does_not_claim_shared_files(tmp_path: Path) -> None:
    """前一部片的视频与旧文件都已移走, 目录里只剩 B 的旧文件: 快照 (已知片名) 里有 A, B 仍不认领无前缀文件."""
    root = tmp_path / "lib"
    d = root / "src" / "multi"
    _write(d / "BBBB-002.nfo")
    _write(d / "poster.jpg")
    alone = plan_film(_inputs(root, d, stem="BBBB-002", number="BBBB-002", known_titles=frozenset({"bbbb-002"})))
    assert _names(alone.files) == ["BBBB-002.nfo", "poster.jpg"]
    with_snapshot = plan_film(
        _inputs(root, d, stem="BBBB-002", number="BBBB-002", known_titles=frozenset({"aaaa-001", "bbbb-002"}))
    )
    assert _names(with_snapshot.files) == ["BBBB-002.nfo"]
    assert [item.reason for item in with_snapshot.skips] == [LegacySkipReason.SHARED_DIR]


def test_plan_never_touches_videos_other_films_or_work_files(tmp_path: Path) -> None:
    root = tmp_path / "lib"
    d = root / "src" / "AARM-165"
    _write(d / "AARM-165-C.nfo")  # 别的版本 (名字不同) 的 NFO
    _write(d / "ZZZZ-999.nfo")
    _write(d / "ZZZZ-999-poster.jpg")
    _write(d / "AARM-165.nfo")
    _write(d / f"{TRASH_DIRNAME}" / "x" / "AARM-165.nfo")
    _write(d / "_amane整理记录.csv")
    plan = plan_film(_inputs(root, d))
    assert _names(plan.files) == ["AARM-165.nfo"]


def test_plan_reports_leftover_subtitles_and_skips_them(tmp_path: Path) -> None:
    root = tmp_path / "lib"
    d = root / "src" / "AARM-165"
    _write(d / "AARM-165.nfo")
    _write(d / "AARM-165.chs.srt")
    _write(d / "AARM-165.ass")
    plan = plan_film(_inputs(root, d, subtitle_extensions=(".srt", ".ass")))
    assert _names(plan.files) == ["AARM-165.nfo"]
    assert sorted((s.path.name, s.reason) for s in plan.skips if s.path) == [
        ("AARM-165.ass", LegacySkipReason.SUBTITLE_LEFT),
        ("AARM-165.chs.srt", LegacySkipReason.SUBTITLE_LEFT),
    ]


def test_plan_skips_files_modified_after_organize(tmp_path: Path) -> None:
    root = tmp_path / "lib"
    d = root / "src" / "AARM-165"
    _write(d / "AARM-165.nfo")
    _write(d / "AARM-165-poster.jpg", mtime=NEW)
    _write(d / "extrafanart" / "fanart1.jpg", mtime=NEW)
    _write(d / "extrafanart" / "fanart2.jpg")
    plan = plan_film(_inputs(root, d))
    assert _names(plan.files) == ["AARM-165.nfo", "fanart2.jpg"]
    assert sorted(s.path.name for s in plan.skips if s.path and s.reason is LegacySkipReason.NEWER) == [
        "AARM-165-poster.jpg",
        "fanart1.jpg",
    ]


def test_plan_excludes_current_products_when_organized_in_place(tmp_path: Path) -> None:
    """原地整理: 源目录就是去向目录. 新 NFO / 图片 / 预告片 / 剧照目录是成品, 绝不能当旧文件."""
    root = tmp_path / "lib"
    d = root / "AARM-165"
    _write(d / "AARM-165.mp4", b"video")
    # 成品 (整理刚写的)
    nfo = _write(d / "AARM-165.nfo", b"new")
    poster = _write(d / "AARM-165-poster.jpg", b"new")
    _write(d / "extrafanart" / "fanart1.jpg", b"new")
    # 旧文件: 旧视频名 AARM165 下的旧资源
    _write(d / "AARM165.nfo")
    _write(d / "AARM165-poster.jpg")
    inputs = _inputs(
        root,
        d,
        stem="AARM165",
        number="AARM165",
        dest_video=d / "AARM-165.mp4",
        protected_files=frozenset({_key(nfo), _key(poster)}),
        protected_dirs=frozenset({_key(d / "extrafanart")}),
    )
    plan = plan_film(inputs)
    assert _names(plan.files) == ["AARM165-poster.jpg", "AARM165.nfo"]


def _key(path: Path) -> str:
    return path_key(path)


def test_plan_in_place_same_name_products_are_never_listed(tmp_path: Path) -> None:
    """视频名没变的原地整理: 旧文件与成品同名, 全部受保护, 清单为空."""
    root = tmp_path / "lib"
    d = root / "AARM-165"
    _write(d / "AARM-165.mp4", b"video")
    files = [_write(d / n, b"new") for n in ("AARM-165.nfo", "AARM-165-poster.jpg", "AARM-165-trailer.mp4")]
    plan = plan_film(
        _inputs(
            root,
            d,
            source_video=d / "AARM-165.mp4",
            dest_video=d / "AARM-165.mp4",
            protected_files=frozenset(_key(f) for f in files),
        )
    )
    assert plan.files == []


def test_plan_refuses_directory_outside_library_and_missing_directory(tmp_path: Path) -> None:
    root = tmp_path / "lib"
    root.mkdir()
    outside = tmp_path / "elsewhere" / "AARM-165"
    _write(outside / "AARM-165.nfo")
    assert plan_film(_inputs(root, outside)).film_skip is LegacySkipReason.OUTSIDE_LIBRARY
    assert plan_film(_inputs(root, root / "gone")).film_skip is LegacySkipReason.SOURCE_DIR_MISSING


def test_plan_library_root_does_not_claim_bare_files(tmp_path: Path) -> None:
    root = tmp_path / "lib"
    _write(root / "AARM-165.nfo")
    _write(root / "poster.jpg")
    plan = plan_film(_inputs(root, root))
    assert _names(plan.files) == ["AARM-165.nfo"]
    assert [s.reason for s in plan.skips] == [LegacySkipReason.LIBRARY_ROOT]


@requires_symlink
def test_plan_does_not_follow_links(tmp_path: Path) -> None:
    root = tmp_path / "lib"
    d = root / "src" / "AARM-165"
    outside = _write(tmp_path / "elsewhere" / "real.nfo")
    d.mkdir(parents=True)
    (d / "AARM-165.nfo").symlink_to(outside)
    real_dir = tmp_path / "elsewhere" / "stills"
    _write(real_dir / "a.jpg")
    (d / "extrafanart").symlink_to(real_dir, target_is_directory=True)
    plan = plan_film(_inputs(root, d))
    assert plan.files == []
    assert sorted(s.reason for s in plan.skips) == [LegacySkipReason.LINK, LegacySkipReason.LINK]
    assert outside.exists()
    assert (real_dir / "a.jpg").exists()


# --- 执行 ---


def _run(plan, tmp_path: Path, *, remove_empty_dirs: bool = True, retain: bool = True, files=None):
    batch = TrashBatch.start(TrashBatchKind.LEGACY_CLEANUP)
    return execute_film(
        plan,
        plan.files if files is None else files,
        batch=batch,
        retain_dir=(tmp_path / "data" / "legacy_files") if retain else None,
        remove_empty_dirs=remove_empty_dirs,
    )


def test_execute_moves_into_trash_keeps_nfo_copy_and_removes_empty_dirs(tmp_path: Path) -> None:
    root = tmp_path / "lib"
    d = _legacy_folder(root)
    _write(d / "Thumbs.db")
    _write(d / "extrafanart" / ".DS_Store")
    plan = plan_film(_inputs(root, d))
    outcome = _run(plan, tmp_path)

    assert len(outcome.moved) == 15  # 14 个旧文件 + 剧照目录里的 .DS_Store (目录内容整体算剧照)
    assert outcome.failed == [] and outcome.skipped == []
    assert not d.exists()  # 番号文件夹变空 (只剩系统产物, 一并挪走) 后删掉
    assert (root / "src").exists() is False or not list((root / "src").iterdir())
    assert root.is_dir()
    assert outcome.batch is not None
    batch_dir = root / TRASH_DIRNAME / outcome.batch
    assert (batch_dir / "src" / "AARM-165" / "AARM-165-trailer.mp4").read_bytes() == b"old"
    assert (batch_dir / "src" / "AARM-165" / "extrafanart" / "fanart1.jpg").exists()
    assert (batch_dir / "src" / "AARM-165" / "Thumbs.db").exists()
    # 旧 NFO 留底: 两份内容相同只存一份, 索引每个原路径一行
    store = tmp_path / "data" / "legacy_files" / "nfo"
    assert [p.name for p in store.glob("*.nfo")] and len(list(store.glob("*.nfo"))) == 1
    index = [
        json.loads(line)
        for line in (tmp_path / "data" / "legacy_files" / "index.jsonl").read_text(encoding="utf-8").splitlines()
    ]
    assert sorted(Path(row["path"]).name for row in index) == ["AARM-165.nfo", "movie.nfo"]
    assert {row["batch"] for row in index} == {outcome.batch}
    assert all(row["number"] == "AARM-165" and row["metadata_id"] == 7 for row in index)


def test_execute_keeps_directory_when_something_else_is_inside(tmp_path: Path) -> None:
    root = tmp_path / "lib"
    d = root / "src" / "AARM-165"
    _write(d / "AARM-165.nfo")
    _write(d / "notes.txt", b"mine")
    outcome = _run(plan_film(_inputs(root, d)), tmp_path)
    assert len(outcome.moved) == 1
    assert (d / "notes.txt").read_bytes() == b"mine"
    assert outcome.dirs_removed == 0


def test_execute_without_dir_removal_keeps_empty_directories(tmp_path: Path) -> None:
    root = tmp_path / "lib"
    d = root / "src" / "AARM-165"
    _write(d / "AARM-165.nfo")
    outcome = _run(plan_film(_inputs(root, d)), tmp_path, remove_empty_dirs=False)
    assert len(outcome.moved) == 1
    assert d.is_dir() and not list(d.iterdir())


def test_execute_removes_empty_parent_chain_but_never_the_library_root(tmp_path: Path) -> None:
    root = tmp_path / "lib"
    d = root / "Studio" / "AARM-165"
    _write(d / "AARM-165.nfo")
    outcome = _run(plan_film(_inputs(root, d)), tmp_path)
    assert outcome.dirs_removed == 2
    assert not (root / "Studio").exists()
    assert root.is_dir() and (root / TRASH_DIRNAME).is_dir()


def test_execute_keeps_parent_that_still_has_other_films(tmp_path: Path) -> None:
    root = tmp_path / "lib"
    d = root / "Studio" / "AARM-165"
    _write(d / "AARM-165.nfo")
    _write(root / "Studio" / "OTHER-1" / "OTHER-1.mp4", b"v")
    outcome = _run(plan_film(_inputs(root, d)), tmp_path)
    assert outcome.dirs_removed == 1
    assert (root / "Studio" / "OTHER-1" / "OTHER-1.mp4").exists()


def test_execute_reverifies_each_file(tmp_path: Path) -> None:
    """预览之后文件被换掉 / 删掉 / 改成链接: 变了的跳过并报告, 其余照常."""
    root = tmp_path / "lib"
    d = root / "src" / "AARM-165"
    _write(d / "AARM-165.nfo")
    poster = _write(d / "AARM-165-poster.jpg")
    _write(d / "AARM-165-thumb.jpg")
    fanart = _write(d / "AARM-165-fanart.jpg")
    plan = plan_film(_inputs(root, d))
    poster.write_bytes(b"replaced by the user, longer")  # 大小变了
    fanart.unlink()
    outcome = _run(plan, tmp_path)
    assert _names(outcome.moved) == ["AARM-165-thumb.jpg", "AARM-165.nfo"]
    assert sorted((s.path.name, s.reason) for s in outcome.skipped if s.path) == [
        ("AARM-165-fanart.jpg", LegacySkipReason.CHANGED),
        ("AARM-165-poster.jpg", LegacySkipReason.CHANGED),
    ]
    assert poster.exists()


def test_execute_only_acts_on_the_planned_subset(tmp_path: Path) -> None:
    root = tmp_path / "lib"
    d = root / "src" / "AARM-165"
    keep = _write(d / "AARM-165-poster.jpg")
    _write(d / "AARM-165.nfo")
    stranger = _write(d / "AARM-165-unlisted.nfo")
    plan = plan_film(_inputs(root, d))
    wanted = [item for item in plan.files if item.path.name == "AARM-165.nfo"]
    forged = LegacyFile(stranger, LegacyKind.NFO, stranger.stat().st_size, stranger.stat().st_mtime_ns)
    outcome = _run(plan, tmp_path, files=[*wanted, forged])
    assert _names(outcome.moved) == ["AARM-165.nfo"]
    assert keep.exists() and stranger.exists()


def test_execute_refuses_whole_film_when_source_video_is_back_or_dest_video_gone(tmp_path: Path) -> None:
    root = tmp_path / "lib"
    d = root / "src" / "AARM-165"
    nfo = _write(d / "AARM-165.nfo")
    inputs = _inputs(root, d)
    plan = plan_film(inputs)
    inputs.source_video.write_bytes(b"copy mode: still here")
    outcome = _run(plan, tmp_path)
    assert outcome.moved == [] and nfo.exists()
    assert {s.reason for s in outcome.skipped} == {LegacySkipReason.SOURCE_VIDEO_PRESENT}
    inputs.source_video.unlink()
    inputs.dest_video.unlink()
    outcome = _run(plan, tmp_path)
    assert outcome.moved == [] and nfo.exists()
    assert {s.reason for s in outcome.skipped} == {LegacySkipReason.VIDEO_MISSING}


def test_nfo_is_not_moved_when_retention_fails(tmp_path: Path) -> None:
    root = tmp_path / "lib"
    d = root / "src" / "AARM-165"
    nfo = _write(d / "AARM-165.nfo")
    poster = _write(d / "AARM-165-poster.jpg")
    plan = plan_film(_inputs(root, d))
    blocker = tmp_path / "data"
    blocker.write_bytes(b"a file where the retention directory should go")
    outcome = _run(plan, tmp_path)
    assert _names(outcome.moved) == ["AARM-165-poster.jpg"]
    assert [(s.path.name, s.reason) for s in outcome.skipped if s.path] == [
        ("AARM-165.nfo", LegacySkipReason.NFO_RETAIN_FAILED)
    ]
    assert nfo.exists() and not poster.exists()
    # 没有可用的留底目录时同样不挪 NFO
    outcome = _run(plan_film(_inputs(root, d)), tmp_path, retain=False)
    assert outcome.moved == [] and nfo.exists()


def test_retain_nfo_is_content_addressed_and_appends_index(tmp_path: Path) -> None:
    a = _write(tmp_path / "a" / "x.nfo", b"<movie>same</movie>")
    b = _write(tmp_path / "b" / "y.nfo", b"<movie>same</movie>")
    c = _write(tmp_path / "c" / "z.nfo", b"<movie>different</movie>")
    retain = tmp_path / "keep"
    shas = [retain_nfo(p, retain, library_id=1, metadata_id=None, number="N-1", batch="b1") for p in (a, b, c)]
    assert shas[0] == shas[1] != shas[2]
    stored = sorted(p.name for p in (retain / "nfo").iterdir())
    assert stored == sorted(f"{sha}.nfo" for sha in set(shas))
    assert (retain / "nfo" / f"{shas[0]}.nfo").read_bytes() == b"<movie>same</movie>"
    rows = [json.loads(line) for line in (retain / "index.jsonl").read_text(encoding="utf-8").splitlines()]
    assert [row["path"] for row in rows] == [str(a), str(b), str(c)]
    assert rows[0]["size"] == len(b"<movie>same</movie>") and rows[0]["sha256"] == shas[0]
    assert not any(p.name.endswith(".amane-part") for p in (retain / "nfo").iterdir())


def test_restore_round_trip_including_extrafanart_and_removed_directory(tmp_path: Path) -> None:
    """回收批次可以整批还原: 含 extrafanart 里的文件, 以及已被删掉的番号文件夹 (重建)."""
    root = tmp_path / "lib"
    d = _legacy_folder(root)
    before = {p.relative_to(root).as_posix(): p.read_bytes() for p in d.rglob("*") if p.is_file()}
    outcome = _run(plan_film(_inputs(root, d)), tmp_path)
    assert not d.exists()

    listing = list_image_trash.sync(root)
    assert [b.name for b in listing.batches] == [outcome.batch]
    assert listing.batches[0].manifest.kind is TrashBatchKind.LEGACY_CLEANUP
    entries = listing.batches[0].entries
    assert {e.path for e in entries} == set(before)
    assert not any(e.original_exists for e in entries)

    results = restore_from_trash.sync(
        root,
        [RestoreItem(batch=outcome.batch or "", path=e.path) for e in entries],
        TrashBatch.start(TrashBatchKind.RESTORE),
    )
    assert {r.outcome for r in results} == {RestoreOutcome.RESTORED}
    after = {p.relative_to(root).as_posix(): p.read_bytes() for p in d.rglob("*") if p.is_file()}
    assert after == before
    assert not (root / TRASH_DIRNAME / (outcome.batch or "")).exists()


def test_execute_in_test_mode_is_journalled_and_undoable(tmp_path: Path, test_mode_journal: ChangeJournal) -> None:
    """测试模式: 挪动与删空目录都记账, 全部撤回后源目录与文件原样回来."""
    root = tmp_path / "lib"
    d = root / "Studio" / "AARM-165"
    _write(d / "AARM-165.nfo", b"nfo")
    _write(d / "extrafanart" / "fanart1.jpg", b"img")
    _write(d / "Thumbs.db", b"junk")
    outcome = _run(plan_film(_inputs(root, d)), tmp_path)
    assert len(outcome.moved) == 2
    assert not (root / "Studio").exists()

    statuses = [undo_fs_entry(entry).status for entry in reversed(test_mode_journal.effective_entries())]
    assert UndoStatus.FAILED not in statuses and statuses
    assert (d / "AARM-165.nfo").read_bytes() == b"nfo"
    assert (d / "extrafanart" / "fanart1.jpg").read_bytes() == b"img"
    assert (d / "Thumbs.db").read_bytes() == b"junk"


def test_execute_detects_same_size_rewrite_by_mtime(tmp_path: Path) -> None:
    """复验比较的是纳秒级 mtime: 同一秒内改过内容 (大小相同) 也能发现."""
    root = tmp_path / "lib"
    d = root / "src" / "AARM-165"
    path = _write(d / "AARM-165-poster.jpg", b"aaaa")
    plan = plan_film(_inputs(root, d))
    before = path.stat().st_mtime_ns
    path.write_bytes(b"bbbb")
    os.utime(path, ns=(before + 1000, before + 1000))  # 只差 1 微秒, 还在同一秒里
    assert path.stat().st_mtime_ns // 10**9 == before // 10**9
    outcome = _run(plan, tmp_path)
    assert outcome.moved == [] and path.exists()
    assert [s.reason for s in outcome.skipped] == [LegacySkipReason.CHANGED]


# --- 同一部片的其他版本 / 分段还在源目录 ---


@pytest.mark.parametrize("sibling", ["AARM-165.mp4", "AARM-165-CD2.mp4", "AARM-165-C.mp4"])
def test_other_version_still_in_the_directory_blocks_the_whole_film(tmp_path: Path, sibling: str) -> None:
    root = tmp_path / "lib"
    d = _legacy_folder(root)
    stem = "AARM-165-CD1" if sibling == "AARM-165-C.mp4" else "AARM-165-C"
    _write(d / sibling, b"still here")
    plan = plan_film(_inputs(root, d, stem=stem))
    assert plan.film_skip is LegacySkipReason.OTHER_VERSION_PRESENT
    assert plan.files == [] and plan.film_skip_detail == sibling


def test_trailer_video_and_the_destination_video_do_not_count_as_other_versions(tmp_path: Path) -> None:
    root = tmp_path / "lib"
    d = _legacy_folder(root)  # 里面有 AARM-165-trailer.mp4
    inputs = _inputs(root, d, stem="AARM-165-C", dest_video=d / "AARM-165.mp4")
    inputs.dest_video.write_bytes(b"in place")
    plan = plan_film(inputs)
    assert plan.film_skip is None
    assert "AARM-165.mp4" not in _names(plan.files)


def test_execute_refuses_when_another_version_appears_after_the_plan(tmp_path: Path) -> None:
    root = tmp_path / "lib"
    d = _legacy_folder(root)
    plan = plan_film(_inputs(root, d, stem="AARM-165-C"))
    assert plan.files
    _write(d / "AARM-165.mp4", b"came back")
    outcome = _run(plan, tmp_path)
    assert outcome.moved == []
    assert {item.reason for item in outcome.skipped} == {LegacySkipReason.OTHER_VERSION_PRESENT}
    assert (d / "AARM-165.nfo").exists() and (d / "extrafanart" / "fanart1.jpg").exists()


# --- 剧照 / 演员头像目录里只认图片 ---


def test_extrafanart_only_claims_images_and_keeps_the_directory(tmp_path: Path) -> None:
    root = tmp_path / "lib"
    d = root / "src" / "AARM-165"
    _write(d / "AARM-165.nfo")
    _write(d / "extrafanart" / "fanart1.jpg")
    _write(d / "extrafanart" / "Thumbs.db")
    for name in ("clip.mp4", "AARM-165.srt", "notes.txt"):
        _write(d / "extrafanart" / name)
    plan = plan_film(_inputs(root, d))
    assert _names(plan.files) == ["AARM-165.nfo", "Thumbs.db", "fanart1.jpg"]
    assert sorted(
        item.path.name for item in plan.skips if item.path is not None and item.reason is LegacySkipReason.NOT_IMAGE
    ) == [
        "AARM-165.srt",
        "clip.mp4",
        "notes.txt",
    ]
    outcome = _run(plan, tmp_path)
    assert outcome.failed == []
    for name in ("clip.mp4", "AARM-165.srt", "notes.txt"):
        assert (d / "extrafanart" / name).read_bytes() == b"old"
    assert not (d / "extrafanart" / "fanart1.jpg").exists()


# --- 目录链接不越界 ---


@requires_symlink
def test_source_directory_linking_outside_the_library_is_refused(tmp_path: Path) -> None:
    root = tmp_path / "lib"
    outside = tmp_path / "elsewhere" / "AARM-165"
    _write(outside / "AARM-165.nfo")
    _write(outside / "AARM-165-poster.jpg")
    (root / "src").mkdir(parents=True)
    link = root / "src" / "AARM-165"
    link.symlink_to(outside, target_is_directory=True)
    plan = plan_film(_inputs(root, link))
    assert plan.files == []
    assert plan.film_skip in (LegacySkipReason.OUTSIDE_LIBRARY, LegacySkipReason.LINK_IN_PATH)
    assert (outside / "AARM-165.nfo").exists()


@pytest.mark.skipif(sys.platform != "win32", reason="junction 只有 Windows 有")
def test_junction_in_the_source_path_is_refused_and_never_pruned(tmp_path: Path) -> None:
    root = tmp_path / "lib"
    outside = tmp_path / "elsewhere" / "AARM-165"
    _write(outside / "AARM-165.nfo")
    (root / "src").mkdir(parents=True)
    junction = root / "src" / "AARM-165"
    make_junction(junction, outside)
    plan = plan_film(_inputs(root, junction))
    assert plan.files == []
    assert plan.film_skip in (LegacySkipReason.OUTSIDE_LIBRARY, LegacySkipReason.LINK_IN_PATH)

    # 指向库外的空目录: 目录交接点不是「空目录」, 不能被当成空文件夹删掉.
    empty_target = tmp_path / "elsewhere" / "empty"
    empty_target.mkdir(parents=True)
    empty_link = root / "src" / "EMPTY"
    make_junction(empty_link, empty_target)
    assert _prune_dir(empty_link, TrashBatch.start(TrashBatchKind.LEGACY_CLEANUP), root) is False
    assert empty_link.exists() and empty_target.exists()
    assert (outside / "AARM-165.nfo").exists()


@requires_symlink
def test_link_to_directory_named_like_stills_is_reported_on_every_platform(tmp_path: Path) -> None:
    root = tmp_path / "lib"
    d = root / "src" / "AARM-165"
    d.mkdir(parents=True)
    real = tmp_path / "elsewhere" / "stills"
    _write(real / "a.jpg")
    (d / "extrafanart").symlink_to(real, target_is_directory=True)
    (d / ".actors").symlink_to(real, target_is_directory=True)
    plan = plan_film(_inputs(root, d))
    assert plan.files == []
    assert [item.reason for item in plan.skips] == [LegacySkipReason.LINK, LegacySkipReason.LINK]


# --- 原地改名整理: 新字幕不是残留 ---


def test_in_place_rename_does_not_report_the_new_subtitle_as_leftover(tmp_path: Path) -> None:
    root = tmp_path / "lib"
    d = root / "src" / "AARM-165"
    _write(d / "AARM-165.nfo")
    _write(d / "AARM-165-old.chs.srt")  # 真正的残留
    _write(d / "AARM-165.chs.srt")  # 随去向视频新放的成品
    dest = _write(d / "AARM-165.mp4", b"video")
    plan = plan_film(
        _inputs(
            root, d, stem="AARM-165-old", dest_video=dest, protected_files=frozenset({path_key(d / "AARM-165.nfo")})
        )
    )
    left = [
        item.path.name for item in plan.skips if item.path is not None and item.reason is LegacySkipReason.SUBTITLE_LEFT
    ]
    assert left == ["AARM-165-old.chs.srt"]


@pytest.mark.parametrize("sibling", ["abc-123.MKV", "ABC-123.rmvb", "ABC-123.M2TS", "ABC-123.mpeg", "ABC-123.3gp"])
def test_other_version_with_an_extension_missing_from_the_settings_still_blocks(tmp_path: Path, sibling: str) -> None:
    """设置里的视频扩展名只有 mp4: 别的格式 / 大写扩展名的另一个版本同样让整部片跳过."""
    root = tmp_path / "lib"
    d = _legacy_folder(root)
    _write(d / sibling, b"still here")
    plan = plan_film(_inputs(root, d, stem="ABC-123-C", number="ABC-123", video_extensions=frozenset({".mp4"})))
    assert plan.film_skip is LegacySkipReason.OTHER_VERSION_PRESENT
    assert plan.files == []


# --- (fork) 读不到不等于没有别的版本 ---


@pytest.mark.parametrize("broken", ["scandir", "lstat"])
def test_unreadable_source_blocks_the_whole_film(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, broken: str) -> None:
    root = tmp_path / "lib"
    d = _legacy_folder(root)
    plan = plan_film(_inputs(root, d, stem="AARM-165-C"))
    assert plan.files
    _write(d / "AARM-165.mp4", b"other version")
    if broken == "scandir":

        def scandir(*_args: object) -> object:
            raise PermissionError("offline")

        monkeypatch.setattr("amane.organize.legacy_cleanup._scan", scandir)
    else:
        real = Path.lstat

        def lstat(self: Path) -> object:
            if self.name == "AARM-165.mp4":
                raise PermissionError("offline")
            return real(self)

        monkeypatch.setattr(Path, "lstat", lstat)

    outcome = _run(plan, tmp_path)
    assert outcome.moved == []
    assert {item.reason for item in outcome.skipped} == {LegacySkipReason.OTHER_VERSION_UNKNOWN}
    again = plan_film(_inputs(root, d, stem="AARM-165-C"))
    assert again.film_skip is LegacySkipReason.OTHER_VERSION_UNKNOWN
    assert again.files == []


def test_a_late_read_failure_never_lists_shared_files(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """(fork, Q421) 目录后面某一次读失败时, 有别的片痕迹的目录里的共用文件不进清单."""
    root = tmp_path / "lib"
    d = _legacy_folder(root)
    shared = [_write(d / "poster.jpg"), _write(d / "movie.nfo")]
    _write(d / "XYZ-999.nfo")
    real, reads = os.scandir, []

    def flaky(path: object = ".") -> object:
        if Path(str(path)) == d:
            reads.append(path)
            if len(reads) == 4:
                raise PermissionError("offline")
        return real(path)  # type: ignore[call-overload]

    with monkeypatch.context() as patch:
        patch.setattr(os, "scandir", flaky)
        plan = plan_film(_inputs(root, d))
    assert not {item.path for item in plan.files} & set(shared)


def test_plan_skips_the_film_when_a_parent_cannot_be_checked(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """(fork, Q421) 上级某一级 lstat 失败: 没查成不是「没有链接」."""
    root = tmp_path / "lib"
    d = _legacy_folder(root)
    real = Path.lstat

    def lstat(self: Path) -> os.stat_result:
        if self == root / "src":
            raise PermissionError("offline")
        return real(self)

    monkeypatch.setattr(Path, "lstat", lstat)
    plan = plan_film(_inputs(root, d))
    assert plan.film_skip is LegacySkipReason.OTHER_VERSION_UNKNOWN
    assert plan.files == []


def test_plan_keeps_shared_files_when_the_snapshot_could_not_read(tmp_path: Path) -> None:
    """(fork, Q421) 整理开始时没读出目录: 共用文件不清, 记成没查成."""
    root = tmp_path / "lib"
    d = _legacy_folder(root)
    _write(d / "poster.jpg", b"shared")
    plan = plan_film(_inputs(root, d, known_titles=frozenset({UNREAD_TITLES})))
    assert d / "poster.jpg" not in {item.path for item in plan.files}
    assert (LegacySkipReason.OTHER_VERSION_UNKNOWN, d / "poster.jpg") in {(s.reason, s.path) for s in plan.skips}


@pytest.mark.parametrize(("error", "winerror"), [(PermissionError, None), (FileNotFoundError, 53)])
def test_unreadable_source_dir_is_not_reported_vanished(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, error: type[OSError], winerror: int | None
) -> None:
    """(fork) 目录读不出 (含报成「不存在」的网络错误) 不算已经不在: 整理记录不能标成清干净."""
    root = tmp_path / "lib"
    d = _legacy_folder(root)
    real = Path.stat

    def stat(self: Path, **kwargs: object) -> os.stat_result:
        if self == d:
            exc = error("offline")
            if winerror is not None:
                exc.winerror = winerror  # type: ignore[attr-defined]
            raise exc
        return real(self, **kwargs)  # type: ignore[arg-type]

    real_isdir = os.path.isdir

    def isdir(path: str | os.PathLike[str]) -> bool:
        return Path(path) != d and real_isdir(path)

    with monkeypatch.context() as patch:
        patch.setattr(Path, "stat", stat)
        patch.setattr(os.path, "isdir", isdir)  # 出错时它只回假, 分不出「读不出」和「不在」
        plan = plan_film(_inputs(root, d))
    assert plan.film_skip is LegacySkipReason.SOURCE_DIR_MISSING
    assert "offline" in plan.film_skip_detail


def test_a_removed_source_dir_is_still_vanished(tmp_path: Path) -> None:
    root = tmp_path / "lib"
    root.mkdir()
    plan = plan_film(_inputs(root, root / "gone"))
    assert plan.film_skip is LegacySkipReason.SOURCE_DIR_MISSING
    assert plan.film_skip_detail == ""


def test_unreachable_share_is_not_no_other_version(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    root = tmp_path / "lib"
    d = _legacy_folder(root)
    inputs = _inputs(root, d)

    def scan(*_args: object) -> object:
        exc = FileNotFoundError("offline")
        exc.winerror = 67  # type: ignore[attr-defined]
        raise exc

    monkeypatch.setattr("amane.organize.legacy_cleanup._scan", scan)
    with pytest.raises(FileNotFoundError):
        other_version_present(inputs)


def test_execution_skip_says_why_the_parent_is_unreadable(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    root = tmp_path / "lib"
    d = _legacy_folder(root)
    plan = plan_film(_inputs(root, d))
    assert plan.files
    real = Path.lstat

    def lstat(self: Path) -> os.stat_result:
        if self == root / "src":
            raise PermissionError("offline")
        return real(self)

    monkeypatch.setattr(Path, "lstat", lstat)
    outcome = _run(plan, tmp_path)
    assert outcome.moved == []
    assert outcome.skipped
    assert all("上级目录读不出" in item.detail and "offline" in item.detail for item in outcome.skipped)


def test_unread_snapshot_keeps_shared_files_after_the_other_title_left(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """(fork, Q421) 开始时源目录读不出、后来能读, 同目录的另一部已挪走且痕迹清掉: 共用文件不认领、不进回收目录."""
    root = tmp_path / "lib"
    d = root / "src" / "flat"
    first = _write(d / "AAA-001.mp4")
    second = _write(d / "BBB-002.mp4")
    buffer = BytesIO()  # 要是真图片: 认领前会看文件头
    Image.new("RGB", (8, 8)).save(buffer, "JPEG")
    shared = _write(d / "poster.jpg", buffer.getvalue())

    def broken(*_args: object) -> object:
        raise PermissionError("offline")

    with monkeypatch.context() as patch:
        patch.setattr(os, "scandir", broken)
        snapshot = snapshot_titles({d}, [".mp4"])
    first.unlink()
    meta = Metadata(number="BBB-002")
    assert find_legacy_assets(second, meta, None, known_titles=snapshot).poster is None
    second.unlink()
    known = snapshot[path_key(d)] | {"bbb-002"}
    plan = plan_film(_inputs(root, d, stem="BBB-002", number="BBB-002", known_titles=known))
    assert shared not in {item.path for item in plan.files}
    _run(plan, tmp_path)
    assert shared.is_file()
