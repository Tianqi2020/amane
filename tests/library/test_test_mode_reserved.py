"""保留目录 .amane_undo: 与 .amane_trash 同等被扫描 / 清理 / 删除跳过, 但旧图片回收站只管 .amane_trash."""

from pathlib import Path

import pytest

from amane.library import (
    InventoryEntryKind,
    LibraryScan,
    delete_target,
    list_image_trash,
    prune_empty_dirs,
    scan_inventory,
)
from amane.library.delete import ancestor_dirs
from amane.library.journal import ChangeJournal
from amane.library.rules import TRASH_DIRNAME, UNDO_DIRNAME


@pytest.fixture
def library(tmp_path: Path) -> Path:
    root = tmp_path / "lib"
    (root / "Studio" / "ABC-001").mkdir(parents=True)
    (root / "Studio" / "ABC-001" / "ABC-001.mp4").write_bytes(b"x" * 64)
    (root / UNDO_DIRNAME / "7" / "Studio").mkdir(parents=True)
    (root / UNDO_DIRNAME / "7" / "Studio" / "old.mp4").write_bytes(b"y" * 64)
    (root / UNDO_DIRNAME / "7" / "ad.mp4").write_bytes(b"ad")
    (root / "Studio" / "ad.mp4").write_bytes(b"ad")  # 对照: 保留目录之外的同名文件会进清单
    return root


def test_scan_classifies_nothing_inside_undo_dir(library: Path) -> None:
    scan = LibraryScan(blacklist_patterns=["ad"], min_file_size=1000)
    assert scan.classify(library / UNDO_DIRNAME / "7" / "Studio" / "old.mp4") is None
    assert scan.classify(library / UNDO_DIRNAME / "7" / "ad.mp4") is None
    assert scan.unwanted_kind(library / UNDO_DIRNAME / "7" / "ad.mp4") is None


def test_inventory_neither_lists_nor_counts_the_undo_dir(library: Path) -> None:
    inventory = scan_inventory.sync(
        library,
        library_id=1,
        library_root=library,
        recursive=True,
        patterns=[],
        scan=LibraryScan(blacklist_patterns=["ad"], min_file_size=1000),
        collect_media=True,
    )
    listed = sorted(entry.path.name for entry in inventory.entries if entry.kind is InventoryEntryKind.FILE)
    assert listed == ["ABC-001.mp4", "ad.mp4"]  # 库内两个无效文件; 存放处里同样无效的两个不在其中
    assert all(UNDO_DIRNAME not in entry.path.parts for entry in inventory.entries)
    assert all(UNDO_DIRNAME not in hit.path.parts for hit in inventory.media_hits)
    assert not any(
        entry.kind is InventoryEntryKind.DIR and entry.path.name == UNDO_DIRNAME for entry in inventory.entries
    )


def test_delete_refuses_the_undo_dir_and_subtrees_containing_it(library: Path) -> None:
    refused = delete_target.sync(library / UNDO_DIRNAME, library_root=library)
    assert refused.status == "failed" and "undo" in (refused.error or "")
    assert (library / UNDO_DIRNAME / "7" / "ad.mp4").exists()

    nested = library / "Studio" / "ABC-001" / UNDO_DIRNAME
    nested.mkdir()
    (nested / "keep.txt").write_text("preserved original")
    outcome = delete_target.sync(library / "Studio" / "ABC-001", library_root=library)
    assert outcome.status == "failed" and "reserved" in (outcome.error or "")
    assert (nested / "keep.txt").read_text() == "preserved original"


def test_delete_refuses_a_tree_containing_the_undo_dir_in_test_mode(
    library: Path, test_mode_journal: ChangeJournal
) -> None:
    nested = library / "Studio" / "ABC-001" / UNDO_DIRNAME
    nested.mkdir()
    (nested / "keep.txt").write_text("preserved original")

    outcome = delete_target.sync(library / "Studio" / "ABC-001", library_root=library)

    assert outcome.status == "failed" and "reserved" in (outcome.error or "")
    assert (library / "Studio" / "ABC-001" / "ABC-001.mp4").exists()
    assert test_mode_journal.effective_entries() == []


def test_ancestor_dirs_and_prune_stop_at_reserved_dirs(library: Path) -> None:
    inside = library / UNDO_DIRNAME / "7" / "Studio" / "old.mp4"
    assert ancestor_dirs(inside, library_root=library) == [
        library / UNDO_DIRNAME / "7" / "Studio",
        library / UNDO_DIRNAME / "7",
    ]
    (library / "empty").mkdir()
    result = prune_empty_dirs.sync(
        [library / UNDO_DIRNAME, library / TRASH_DIRNAME, library / "empty"], library_root=library
    )
    assert result.removed == 1
    assert (library / UNDO_DIRNAME).is_dir()


def test_image_trash_listing_only_reads_the_trash_dir(library: Path) -> None:
    (library / UNDO_DIRNAME / "7" / "thumb.jpg").write_bytes(b"jpg")
    listing = list_image_trash.sync(library)
    assert listing.batches == []
