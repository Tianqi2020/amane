"""测试模式端到端: 真实 handler 跑完 ORGANIZE / DELETE / 回收站还原 / NFO 还原后, 撤回让目录树逐字节回到改动前."""

from pathlib import Path
from typing import TYPE_CHECKING, Any, cast

import pytest
from PIL import Image

from amane.config import HotSettings, ScrapingConfig
from amane.db.models import MediaFileStatus, TaskType
from amane.enums import LinkMode, MoveMode
from amane.handlers import (
    DeleteHandler,
    DeletePayload,
    LibraryTaskLocks,
    OrganizeHandler,
    OrganizePayload,
    TestModeUndoHandler,
    TestModeUndoPayload,
)
from amane.handlers.protocol import TaskResult
from amane.library import InventoryStore, LibraryScan, TrashBatch, TrashBatchKind, fsops, scan_inventory
from amane.library.delete import delete_target
from amane.library.journal import ChangeJournal, JournalOp, set_journal
from amane.library.rules import TRASH_DIRNAME, UNDO_DIRNAME
from amane.library.trash import RestoreItem, move_to_trash, restore_from_trash
from amane.media.nfo_backup import NfoBackupOutcome, RestoreOutcome, backup_existing_nfo, restore_nfo_backup
from tests.helpers import requires_symlink, tree_snapshot

if TYPE_CHECKING:
    from amane.db.models import Library
    from amane.db.repository import Repository
    from amane.handlers.models import OrganizeResult, TestModeUndoResult
    from amane.media import ResourceStore
    from amane.net.http import WebClient


class _ImageClient:
    """只为 ResourceStore 供图: 下载写出纯蓝 JPEG, 与库里已有的红图字节不同."""

    async def download(self, url: str, dest: Path, **kwargs) -> bool:
        dest.parent.mkdir(parents=True, exist_ok=True)
        Image.new("RGB", (200, 280), "blue").save(dest)
        return True


def _red(path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    Image.new("RGB", (200, 280), "red").save(path)


class _World:
    """一个小库: incoming 里有待整理的视频与字幕, 落盘位置上已有用户的 NFO 与图片."""

    def __init__(self, repo: Repository, store: ResourceStore, tmp_path: Path) -> None:
        self.repo = repo
        self.store = store
        self.tmp = tmp_path
        self.root = tmp_path / "lib"
        self.links = tmp_path / "emby"
        self.locks = LibraryTaskLocks()
        self.library: Library | None = None
        self.media_id = 0
        self.src = self.root / "incoming" / "MIDV-123.mp4"
        self.dest_dir = self.root / "Studio" / "MIDV-123"

    async def build(self, *, mode: MoveMode = MoveMode.MOVE, linked: bool = False) -> None:
        self.src.parent.mkdir(parents=True)
        self.src.write_bytes(b"video bytes")
        self.src.with_suffix(".srt").write_text("subtitle")
        (self.root / "incoming" / "notes.txt").write_text("left behind")
        # 目的地上已有用户整理过的东西.
        base = self.links if linked else self.dest_dir
        base = base / "Studio" / "MIDV-123" if linked else base
        (base).mkdir(parents=True, exist_ok=True)
        (base / "MIDV-123.nfo").write_text("<movie>user nfo</movie>", encoding="utf-8")
        # 已有同内容的备份: 整理不再另存, 用户的 NFO 被直接覆盖 (测试模式下进存放处).
        (base / "MIDV-123.nfo.bak").write_text("<movie>user nfo</movie>", encoding="utf-8")
        _red(base / "thumb.jpg")
        _red(base / "poster.jpg")
        _red(base / "fanart.jpg")
        if linked:
            # 认得出是指向本库视频的旧指针 (认不出来源的整理不覆盖).
            (base / "MIDV-123.strm").write_text(f"{self.root / 'old' / 'MIDV-123.mp4'}\n", encoding="utf-8")
        kwargs: dict[str, Any] = {"video_template": "{studio}/{number}/{number}.{ext}"}
        if linked:
            kwargs["link_template"] = str(self.links / "{studio}" / "{number}" / "{number}.{ext}")
            kwargs["link_mode"] = LinkMode.STRM
        self.library = await self.repo.create_library(name="t", path=str(self.root), move_mode=mode, **kwargs)
        assert self.library.id is not None
        meta = await self.repo.upsert_metadata(
            number="MIDV-123",
            studio="Studio",
            title="新标题",
            thumb_urls=["https://s/t.jpg"],
            poster_urls=["https://s/p.jpg"],
        )
        media = await self.repo.create_media_file(
            self.library.id,
            path=str(self.src),
            number="MIDV-123",
            status=MediaFileStatus.SCRAPED,
            metadata_id=meta.id,
            has_external_subtitle=True,
        )
        assert media.id is not None
        self.media_id = media.id

    def snapshot(self) -> dict[str, dict[str, dict[str, str]]]:
        out = {"lib": tree_snapshot(self.root)}
        if self.links.exists():
            out["emby"] = tree_snapshot(self.links)
        return out

    async def organize(self) -> TaskResult[OrganizeResult]:
        assert self.library is not None and self.library.id is not None
        config = HotSettings(scraping=ScrapingConfig(keep_existing_images=False))
        handler = OrganizeHandler(
            self.repo,
            config,
            self.store,
            cast("WebClient", _ImageClient()),
            safe_dirs=None,
            library_locks=self.locks,
        )
        result = await handler.handle(OrganizePayload(library_id=self.library.id, path=str(self.root)))
        assert result.success is True
        assert result.result is not None
        assert (result.result.organized, result.result.failed) == (1, 0)
        return result

    async def undo(self) -> TaskResult[TestModeUndoResult]:
        handler = TestModeUndoHandler(self.repo, library_locks=self.locks)
        return await handler.handle(TestModeUndoPayload())


@pytest.fixture
def world(repo: Repository, resource_store: ResourceStore, tmp_path: Path) -> _World:
    return _World(repo, resource_store, tmp_path)


@pytest.mark.asyncio(loop_scope="function")
@pytest.mark.parametrize("mode", [MoveMode.MOVE, MoveMode.COPY, MoveMode.HARDLINK])
async def test_organize_then_undo_restores_tree(
    world: _World, test_mode_journal: ChangeJournal, mode: MoveMode
) -> None:
    await world.build(mode=mode)
    before = world.snapshot()

    await world.organize()

    after = world.snapshot()
    assert after != before
    dest = world.dest_dir / "MIDV-123.mp4"
    assert dest.read_bytes() == b"video bytes"
    assert (world.dest_dir / "MIDV-123.nfo.bak").read_text(encoding="utf-8") == "<movie>user nfo</movie>"
    assert "新标题" in (world.dest_dir / "MIDV-123.nfo").read_text(encoding="utf-8")
    assert (world.root / TRASH_DIRNAME).is_dir()  # 被替换的旧图进了回收目录
    assert (world.root / UNDO_DIRNAME).is_dir()  # 被覆盖的 NFO 等进了存放处
    assert test_mode_journal.effective_entries()
    media = await world.repo.get_media_file(world.media_id)
    assert media is not None and media.path == str(dest)

    result = await world.undo()

    assert result.success is True and result.result is not None
    assert (result.result.skipped, result.result.failed) == (0, 0)
    assert world.snapshot() == before
    assert not (world.root / UNDO_DIRNAME).exists()
    assert not (world.root / TRASH_DIRNAME).exists()
    assert test_mode_journal.effective_entries() == []
    restored = await world.repo.get_media_file(world.media_id)
    assert restored is not None and restored.path == str(world.src)
    assert [(f.task_type, f.payload["library_id"]) for f in result.followups] == [
        (TaskType.REFRESH, world.library.id)  # type: ignore[union-attr]
    ]


@pytest.mark.asyncio(loop_scope="function")
async def test_organize_over_a_different_user_nfo_keeps_an_extra_backup_and_undo_removes_it(
    world: _World, test_mode_journal: ChangeJournal
) -> None:
    """已有 ``.bak`` 而内容不同、现有 NFO 又不是 Amane 写的: 另存带哈希的一份 (整理结果里计数), 撤回时一并还原."""
    await world.build()
    (world.dest_dir / "MIDV-123.nfo.bak").write_text("<movie>older original</movie>", encoding="utf-8")
    before = world.snapshot()

    result = await world.organize()

    assert result.result is not None and result.result.nfo_extra_backups == 1
    extras = list(world.dest_dir.glob("MIDV-123.nfo.*.bak"))
    assert len(extras) == 1 and extras[0].read_text(encoding="utf-8") == "<movie>user nfo</movie>"
    assert (world.dest_dir / "MIDV-123.nfo.bak").read_text(encoding="utf-8") == "<movie>older original</movie>"
    undone = await world.undo()
    assert undone.success is True
    assert world.snapshot() == before


@pytest.mark.asyncio(loop_scope="function")
async def test_undo_round_trip_moves_restores_db_path_matching_disk(
    repo: Repository, tmp_path: Path, test_mode_journal: ChangeJournal
) -> None:
    """同一文件 A→B、B→A、A→B 往返: 每条 MEDIA_PATH 只配一条 MOVE, 撤回后数据库路径与磁盘一致 (都在 A)."""
    root = tmp_path / "lib"
    a, b = root / "a" / "V.mp4", root / "b" / "V.mp4"
    a.parent.mkdir(parents=True)
    b.parent.mkdir(parents=True)
    a.write_bytes(b"video")
    library = await repo.create_library(name="t", path=str(root))
    assert library.id is not None
    media = await repo.create_media_file(library.id, path=str(a))
    assert media.id is not None
    for src, dst in [(a, b), (b, a), (a, b)]:
        fsops.move(src, dst, library_root=root)
        seq = test_mode_journal.begin(
            JournalOp.MEDIA_PATH,
            path=src,
            dest=dst,
            library_root=root,
            media_file_id=media.id,
            library_id=library.id,
        )
        write = await repo.update_media_file_path(media.id, str(dst))
        test_mode_journal.done(seq, ok=write.updated is not None)
    assert b.exists() and not a.exists()

    result = await TestModeUndoHandler(repo, library_locks=LibraryTaskLocks()).handle(TestModeUndoPayload())

    assert result.result is not None and (result.result.skipped, result.result.failed) == (0, 0)
    assert a.exists() and not b.exists()
    row = await repo.get_media_file(media.id)
    assert row is not None and row.path == str(a)


@pytest.mark.asyncio(loop_scope="function")
async def test_organize_ignores_old_nfo_version_for_duplicate_check(
    world: _World, test_mode_journal: ChangeJournal
) -> None:
    """旧 NFO 标「流出」、文件名没有标记: 旧 NFO 不是可信来源 (用户 2026-12-19 定), 整理前不把它的版本记进文件, 查重按普通版判."""
    from amane.organize.duplicates import DuplicateVersion, file_version

    await world.build()
    world.src.with_suffix(".nfo").write_text("<movie><tag>流出</tag></movie>", encoding="utf-8")
    before = await world.repo.get_media_file(world.media_id)
    assert before is not None and before.mosaic is None

    await world.organize()

    media = await world.repo.get_media_file(world.media_id)
    assert media is not None and media.path == str(world.dest_dir / "MIDV-123.mp4")
    assert world.src.with_suffix(".nfo").exists()  # 旧 NFO 没动, 新位置旁只有 amane 写的 NFO
    found = file_version(media, None)
    assert found.version is DuplicateVersion.NORMAL
    assert media.mosaic is None


@pytest.mark.asyncio(loop_scope="function")
@pytest.mark.parametrize("suspend", [True, False])
async def test_undo_does_not_let_watcher_rescrape_restored_files(
    world: _World, test_mode_journal: ChangeJournal, monkeypatch: pytest.MonkeyPatch, suspend: bool
) -> None:
    """还原回原库的文件不会被监控当新文件重新登记 / 刮削 (原行不成幽灵).

    文件先挪回、数据库路径最后才改回; 这段时间里监控的 found 事件到达. 还原期间监控应忽略涉及的库.
    ``suspend=False`` 是对照: 关掉暂停后确实会新建出第二行, 证明测试能抓到问题.
    """
    from amane.enums import LibraryAutomation
    from amane.events import EventBus
    from amane.library import watch_suspension
    from amane.scheduler.service import WatcherService

    await world.build(mode=MoveMode.MOVE)
    assert world.library is not None and world.library.id is not None
    lib_id = world.library.id
    await world.repo.update_library(lib_id, automation=LibraryAutomation.SCRAPE)
    await world.organize()
    service = WatcherService(world.repo, EventBus())
    if not suspend:
        monkeypatch.setattr(watch_suspension.WatchSuspension, "is_suspended", lambda self, path: False)

    original = TestModeUndoHandler._undo_one

    async def undo_one_with_watcher(self, entry, blocked):
        outcome = await original(self, entry, blocked)
        if entry.op is not JournalOp.MEDIA_PATH and world.src.exists():
            await service._on_file_found(world.src, lib_id)  # 文件刚挪回, 监控此时看到它
        return outcome

    monkeypatch.setattr(TestModeUndoHandler, "_undo_one", undo_one_with_watcher)
    result = await world.undo()
    assert result.success is True

    rows = await world.repo.list_media_files(library_id=lib_id, limit=None)
    scrapes = await world.repo.list_tasks(task_types=[TaskType.SCRAPE])
    if suspend:
        assert [r.id for r in rows] == [world.media_id]
        assert rows[0].path == str(world.src)
        assert scrapes == []
    else:
        assert len(rows) == 2 and len(scrapes) == 1


@requires_symlink
@pytest.mark.asyncio(loop_scope="function")
async def test_organize_symlink_mode_then_undo(world: _World, test_mode_journal: ChangeJournal) -> None:
    await world.build(mode=MoveMode.SYMLINK)
    before = world.snapshot()

    await world.organize()
    assert (world.dest_dir / "MIDV-123.mp4").is_symlink()

    result = await world.undo()
    assert result.result is not None and (result.result.skipped, result.result.failed) == (0, 0)
    assert world.snapshot() == before


@pytest.mark.asyncio(loop_scope="function")
async def test_organize_strm_link_tree_then_undo(world: _World, test_mode_journal: ChangeJournal) -> None:
    """strm / NFO / 图片写在库外的链接树里: 旧指针与旧 NFO 进存放处, 撤回后两棵树都回到原样."""
    await world.build(linked=True)
    before = world.snapshot()

    await world.organize()

    strm = world.links / "Studio" / "MIDV-123" / "MIDV-123.strm"
    assert strm.read_text(encoding="utf-8") == f"{world.dest_dir / 'MIDV-123.mp4'}\n"
    assert any(world.links.rglob(UNDO_DIRNAME))

    result = await world.undo()

    assert result.result is not None and (result.result.skipped, result.result.failed) == (0, 0)
    assert world.snapshot() == before
    assert not any(world.links.rglob(UNDO_DIRNAME))


@pytest.mark.asyncio(loop_scope="function")
async def test_organize_with_test_mode_off_writes_no_journal_and_no_store(world: _World, tmp_path: Path) -> None:
    """关闭时直通: 不记账, 不产生 .amane_undo, 旧 NFO 就地覆盖."""
    await world.build()
    quiet = ChangeJournal(tmp_path / "_journal" / "off.jsonl")  # 有路径但未启用
    previous = set_journal(quiet)
    try:
        await world.organize()
    finally:
        set_journal(previous)

    assert quiet.path is not None and not quiet.path.exists()
    assert not (world.root / UNDO_DIRNAME).exists()
    assert not any(world.root.rglob(UNDO_DIRNAME))
    assert "新标题" in (world.dest_dir / "MIDV-123.nfo").read_text(encoding="utf-8")


@pytest.mark.asyncio(loop_scope="function")
async def test_undo_skips_what_the_user_changed_and_keeps_those_entries(
    world: _World, test_mode_journal: ChangeJournal
) -> None:
    await world.build()
    before = world.snapshot()
    await world.organize()
    edited = world.dest_dir / "MIDV-123.nfo"
    edited.write_text("the user rewrote this NFO afterwards", encoding="utf-8")

    result = await world.undo()

    assert result.result is not None
    assert result.result.skipped >= 1 and result.result.failed == 0
    assert any(item.path == str(edited) for item in result.result.items)
    assert edited.read_text(encoding="utf-8") == "the user rewrote this NFO afterwards"
    # 跳过的条目留在账本里, 其余已撤回.
    remaining = test_mode_journal.effective_entries()
    assert remaining and all(e.path is not None for e in remaining)
    assert world.snapshot() != before
    # 被覆盖的用户原件仍完好地留在存放处, 没有因撤回被删.
    stored = list((world.root / UNDO_DIRNAME).rglob("MIDV-123.nfo"))
    assert [p.read_text(encoding="utf-8") for p in stored] == ["<movie>user nfo</movie>"]


@pytest.mark.asyncio(loop_scope="function")
async def test_skipped_move_leaves_database_path_with_the_file(world: _World, test_mode_journal: ChangeJournal) -> None:
    """视频的挪动因原位置被占而跳过时, 数据库路径不能改回旧路径 (文件还在新位置)."""
    await world.build()
    await world.organize()
    dest = world.dest_dir / "MIDV-123.mp4"
    world.src.write_bytes(b"someone else's file")  # 原位置被占

    result = await world.undo()

    assert result.result is not None and result.result.skipped >= 1
    media = await world.repo.get_media_file(world.media_id)
    assert media is not None and media.path == str(dest)
    assert dest.read_bytes() == b"video bytes" and world.src.read_bytes() == b"someone else's file"
    assert any(e.op.value == "media_path" for e in test_mode_journal.effective_entries())


@pytest.mark.asyncio(loop_scope="function")
async def test_undo_keeps_new_nfo_when_stored_original_is_lost(world: _World, test_mode_journal: ChangeJournal) -> None:
    """被覆盖的原 NFO 在存放处丢了: 撤回不删 amane 新写的 NFO, 否则两份都没了."""
    await world.build()
    await world.organize()
    nfo = world.dest_dir / "MIDV-123.nfo"
    assert "user nfo" not in nfo.read_text(encoding="utf-8")
    for stored in (world.root / UNDO_DIRNAME).rglob("MIDV-123.nfo"):
        stored.unlink()

    result = await world.undo()

    assert result.result is not None and result.result.skipped >= 1
    assert nfo.is_file()
    assert any(item.path == str(nfo) for item in result.result.items)


@pytest.mark.asyncio(loop_scope="function")
async def test_undo_with_empty_journal_is_a_noop(world: _World, test_mode_journal: ChangeJournal) -> None:
    await world.build()
    result = await world.undo()
    assert result.success is True and result.result is not None
    assert (result.result.undone, result.result.skipped, result.result.failed) == (0, 0, 0)
    assert result.followups == []


@pytest.mark.asyncio(loop_scope="function")
async def test_delete_then_undo_restores_tree(
    world: _World, test_mode_journal: ChangeJournal, repo: Repository
) -> None:
    root = world.root
    (root / "keep").mkdir(parents=True)
    (root / "keep" / "ABC-001.mp4").write_bytes(b"x" * 64)
    (root / "junk" / "nested").mkdir(parents=True)
    (root / "junk" / "广告.mp4").write_bytes(b"ad")
    (root / "junk" / "nested" / "广告2.mp4").write_bytes(b"ad2")
    (root / "empty" / "deeper").mkdir(parents=True)
    lib = await repo.create_library(name="t", path=str(root), blacklist_patterns=["广告"])
    assert lib.id is not None
    inventory = scan_inventory.sync(
        root,
        library_id=lib.id,
        library_root=root,
        recursive=True,
        patterns=[],
        scan=LibraryScan(blacklist_patterns=["广告"]),
    )
    assert inventory.entries
    store = InventoryStore()
    store.put(inventory)
    before = tree_snapshot(root)

    handler = DeleteHandler(repo, store, HotSettings(), library_locks=world.locks)
    result = await handler.handle(DeletePayload(library_id=lib.id, inventory_id=inventory.inventory_id))

    assert result.success is True and result.result is not None
    assert result.result.deleted >= 1
    assert result.result.freed_bytes == 0  # 测试模式下没有真正释放空间
    assert not (root / "junk" / "广告.mp4").exists()
    assert tree_snapshot(root) != before

    undo = await TestModeUndoHandler(repo, library_locks=world.locks).handle(TestModeUndoPayload())

    assert undo.result is not None and (undo.result.skipped, undo.result.failed) == (0, 0)
    assert tree_snapshot(root) == before
    assert not (root / UNDO_DIRNAME).exists()


@pytest.mark.asyncio(loop_scope="function")
async def test_trash_restore_then_undo_restores_tree(world: _World) -> None:
    """图片回收站还原: 先在测试模式关闭时整理出回收批次, 再开启记账还原, 撤回后回收站原样."""
    await world.build()
    await world.organize()  # 此时账本未启用: 产生 .amane_trash 批次
    batch = next(p for p in (world.root / TRASH_DIRNAME).iterdir() if p.is_dir())
    items = [
        RestoreItem(batch=batch.name, path=p.relative_to(batch).as_posix())
        for p in batch.rglob("*")
        if p.is_file() and p.name != ".amane-batch.json"
    ]
    assert items
    before = world.snapshot()

    journal = ChangeJournal(world.tmp / "_journal2" / "journal.jsonl")
    journal.set_active(True)
    previous = set_journal(journal)
    try:
        results = restore_from_trash.sync(world.root, items, TrashBatch.start(TrashBatchKind.RESTORE))
        assert all(r.outcome.value == "restored" for r in results)
        assert world.snapshot() != before
        undo = await TestModeUndoHandler(world.repo, library_locks=world.locks).handle(TestModeUndoPayload())
    finally:
        set_journal(previous)

    assert undo.result is not None and (undo.result.skipped, undo.result.failed) == (0, 0)
    assert world.snapshot() == before


@pytest.mark.asyncio(loop_scope="function")
async def test_nfo_restore_then_undo_restores_tree(world: _World) -> None:
    await world.build()
    (world.dest_dir / "MIDV-123.nfo.bak").unlink()
    await world.organize()  # 账本未启用: 备份用户的 NFO 并留下 .nfo.bak
    video = world.dest_dir / "MIDV-123.mp4"
    before = world.snapshot()

    journal = ChangeJournal(world.tmp / "_journal2" / "journal.jsonl")
    journal.set_active(True)
    previous = set_journal(journal)
    try:
        outcome = await restore_nfo_backup(video, library_root=world.root)
        assert outcome is RestoreOutcome.RESTORED
        assert (world.dest_dir / "MIDV-123.nfo").read_text(encoding="utf-8") == "<movie>user nfo</movie>"
        assert world.snapshot() != before
        undo = await TestModeUndoHandler(world.repo, library_locks=world.locks).handle(TestModeUndoPayload())
    finally:
        set_journal(previous)

    assert undo.result is not None and (undo.result.skipped, undo.result.failed) == (0, 0)
    assert world.snapshot() == before
    assert (world.dest_dir / "MIDV-123.nfo.bak").exists()


@pytest.mark.asyncio(loop_scope="function")
async def test_nfo_update_then_batch_restore_then_undo_restores_in_one_pass(
    repo: Repository, test_mode_journal: ChangeJournal, tmp_path: Path
) -> None:
    """更新 NFO (备份 + 新建) → NFO 批量还原 → 撤回: 第一次撤回就完整复原, 不留下需要二次撤回的东西."""
    root = tmp_path / "lib"
    root.mkdir()
    video = root / "X.mp4"
    video.write_bytes(b"v")
    nfo = root / "X.nfo"
    nfo.write_text("user nfo")
    before = tree_snapshot(root)
    assert backup_existing_nfo.sync(nfo, library_root=root) is NfoBackupOutcome.BACKED_UP
    fsops.create(nfo, lambda: nfo.write_text("amane nfo"), library_root=root)
    assert await restore_nfo_backup(video, library_root=root) is RestoreOutcome.RESTORED
    assert nfo.read_text() == "user nfo"

    undo = await TestModeUndoHandler(repo, library_locks=LibraryTaskLocks()).handle(TestModeUndoPayload())

    assert undo.result is not None and (undo.result.skipped, undo.result.failed) == (0, 0)
    assert tree_snapshot(root) == before
    assert test_mode_journal.entries() == []


@pytest.mark.asyncio(loop_scope="function")
async def test_image_replace_then_trash_restore_then_undo_restores_in_one_pass(
    repo: Repository, test_mode_journal: ChangeJournal, tmp_path: Path
) -> None:
    """图片替换 (旧图进回收目录, 新图落位) → 回收站还原 → 撤回: 一次完整复原."""
    root = tmp_path / "lib"
    root.mkdir()
    poster = root / "poster.jpg"
    poster.write_bytes(b"old image")
    before = tree_snapshot(root)
    batch = TrashBatch.start(TrashBatchKind.UNKNOWN)
    trashed = move_to_trash(poster, batch, root)
    fsops.create(poster, lambda: poster.write_bytes(b"new image"), library_root=root)
    batch_dir = next(p for p in trashed.parents if p.parent.name == TRASH_DIRNAME)
    items = [RestoreItem(batch=batch_dir.name, path=trashed.relative_to(batch_dir).as_posix())]
    results = restore_from_trash.sync(root, items, TrashBatch.start(TrashBatchKind.RESTORE))
    assert all(r.outcome.value == "restored" for r in results)
    assert poster.read_bytes() == b"old image"

    undo = await TestModeUndoHandler(repo, library_locks=LibraryTaskLocks()).handle(TestModeUndoPayload())

    assert undo.result is not None and (undo.result.skipped, undo.result.failed) == (0, 0)
    assert tree_snapshot(root) == before


@pytest.mark.asyncio(loop_scope="function")
async def test_intent_only_create_does_not_delete_original_left_by_skipped_backup_restore(
    repo: Repository, test_mode_journal: ChangeJournal, tmp_path: Path
) -> None:
    """备份 NFO → 写新 NFO 时进程被杀 (只有意图行) → 还原备份 → 用户再编辑: 还原那步倒不回去, 原件仍在原位, 不能删."""
    root = tmp_path / "lib"
    root.mkdir()
    video = root / "X.mp4"
    video.write_bytes(b"v")
    nfo = root / "X.nfo"
    nfo.write_text("user nfo")
    assert backup_existing_nfo.sync(nfo, library_root=root) is NfoBackupOutcome.BACKED_UP
    test_mode_journal.begin(JournalOp.CREATE, path=nfo, library_root=root)
    nfo.write_text("half")
    assert await restore_nfo_backup(video, library_root=root) is RestoreOutcome.RESTORED
    nfo.write_text("user nfo, edited")

    await TestModeUndoHandler(repo, library_locks=LibraryTaskLocks()).handle(TestModeUndoPayload())

    assert nfo.read_text() == "user nfo, edited"


@pytest.mark.asyncio(loop_scope="function")
async def test_image_replace_then_delete_trash_batch_then_undo_restores_in_one_pass(
    repo: Repository, test_mode_journal: ChangeJournal, tmp_path: Path
) -> None:
    """图片替换 (旧图进回收目录) → 清理面板删掉整个回收批次目录 → 撤回: 原件随批次目录放回后才判断, 一次复原."""
    root = tmp_path / "lib"
    root.mkdir()
    poster = root / "poster.jpg"
    poster.write_bytes(b"old image")
    before = tree_snapshot(root)
    trashed = move_to_trash(poster, TrashBatch.start(TrashBatchKind.UNKNOWN), root)
    fsops.create(poster, lambda: poster.write_bytes(b"new image"), library_root=root)
    batch_dir = next(p for p in trashed.parents if p.parent.name == TRASH_DIRNAME)
    assert delete_target.sync(batch_dir, library_root=root).status == "deleted"

    undo = await TestModeUndoHandler(repo, library_locks=LibraryTaskLocks()).handle(TestModeUndoPayload())

    assert undo.result is not None and (undo.result.skipped, undo.result.failed) == (0, 0)
    assert tree_snapshot(root) == before
    assert test_mode_journal.entries() == []


@pytest.mark.asyncio(loop_scope="function")
async def test_new_image_kept_when_trashed_original_cannot_be_put_back(
    repo: Repository, test_mode_journal: ChangeJournal, tmp_path: Path
) -> None:
    """图片替换 → 清理面板删掉回收目录里的旧图 → 存放处的旧图又被清掉: 旧图放不回来, 新图不能跟着被删."""
    root = tmp_path / "lib"
    root.mkdir()
    poster = root / "poster.jpg"
    poster.write_bytes(b"old image")
    trashed = move_to_trash(poster, TrashBatch.start(TrashBatchKind.UNKNOWN), root)
    fsops.create(poster, lambda: poster.write_bytes(b"new image"), library_root=root)
    assert delete_target.sync(trashed, library_root=root).status == "deleted"
    for stored in [p for p in (root / UNDO_DIRNAME).rglob("*") if p.is_file()]:
        stored.unlink()

    undo = await TestModeUndoHandler(repo, library_locks=LibraryTaskLocks()).handle(TestModeUndoPayload())

    assert undo.result is not None and undo.result.failed >= 1
    assert poster.read_bytes() == b"new image"


@pytest.mark.asyncio(loop_scope="function")
async def test_undo_refuses_when_the_journal_grew_after_confirmation(
    world: _World, test_mode_journal: ChangeJournal
) -> None:
    """(fork) 任务开始时账本里有确认之后的新记录: 什么也不撤."""
    await world.build()
    victim = world.root / "victim.txt"
    victim.write_text("x", encoding="utf-8")
    test_mode_journal.set_active(True)
    fsops.remove(victim, library_root=world.root)
    handler = TestModeUndoHandler(world.repo, library_locks=world.locks)
    with pytest.raises(RuntimeError, match="又有了新记录"):
        await handler.handle(TestModeUndoPayload(through_seq=0))
    assert not victim.exists() and len(test_mode_journal.entries()) == 1
