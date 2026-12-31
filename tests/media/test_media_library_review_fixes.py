"""裁切不卡事件循环, 以及媒体 / 片库里几处读不到、写不进、读不出时的处理."""

from __future__ import annotations

import asyncio
import json
import os
import sys
import threading
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import TYPE_CHECKING, Any, cast

import pytest
from PIL import Image
from structlog.testing import capture_logs

from amane import task_issues
from amane.app.data_usage.fs import remove_entry
from amane.config import HotSettings
from amane.handlers import DeleteHandler, DeletePayload
from amane.handlers import delete as delete_handler
from amane.handlers.op_recovery import recover_interrupted_ops
from amane.library import InventoryStore, delete_target, fsops, op_intents, presence
from amane.library.outputs import OutputsStore, get_outputs, set_outputs
from amane.library.recycle import (
    BATCH_LEDGER_NAME,
    RecycleBatch,
    TrashLedgerItem,
    configure_side_trash,
    recycle,
    side_trash_dirs,
)
from amane.library.trash_janitor import purge_expired
from amane.media import ResourceStore, derived_locator, manual_crop_image, materialize_images, movie_nfo, nfo_backup
from amane.media import pipeline as pipeline_mod
from amane.media import resource_store as resource_store_mod
from amane.media.dmm_dvd_cover import DvdCoverMemory
from amane.media.duga_cover import RULE_SENSITIVE_RESULTS, larger_cover
from amane.media.images import crop_box, crop_poster
from amane.media.movie_nfo import MOVIE_NFO_NAME, MirrorOutcome, ensure_movie_nfo, sync_after_write
from amane.media.pipeline import crop_poster_from_cover
from amane.media.rejections import RejectionLedger
from amane.parsing import ContentType
from amane.sources.safeopen import DatabaseUnavailable
from amane.utils.path import is_volume_mount
from tests.handlers.test_delete import _explicit_inventory, _file_entry
from tests.helpers import make_junction

if TYPE_CHECKING:
    from collections.abc import Callable, Iterator

    from amane.db.repository import Repository
    from amane.net.http import WebClient


@pytest.fixture
def intents(tmp_path: Path) -> Iterator[None]:
    op_intents.configure(tmp_path / "intents")
    yield
    op_intents.configure(None)


@pytest.fixture
def outputs_store(tmp_path: Path) -> Iterator[None]:
    created = OutputsStore(tmp_path / "_data" / "outputs.db")
    previous = set_outputs(created)
    yield
    set_outputs(previous)
    created.close()


class _Client:
    async def head_info(self, url: str, **kwargs: object) -> None:
        return None

    async def download(self, url: str, dest: Path, **kwargs: object) -> bool:
        dest.parent.mkdir(parents=True, exist_ok=True)
        image = Image.linear_gradient("L").resize((800, 538)).convert("RGB")
        image.save(dest, format="JPEG")
        return True


def _off_loop[**P, R](real: Callable[P, R], seen: list[bool]) -> Callable[P, R]:
    """包住同步函数: 它执行期间事件循环能跑别的回调才记 True (在事件循环上执行时回调排不上, 记 False)."""
    loop = asyncio.get_running_loop()

    def wrapper(*args: P.args, **kwargs: P.kwargs) -> R:
        ran = threading.Event()
        loop.call_soon_threadsafe(ran.set)
        seen.append(ran.wait(2))
        return real(*args, **kwargs)

    return wrapper


# --- 裁切在线程里做, 结果一字节不变 ---


async def _source(store: ResourceStore, url: str) -> Path:
    path = await store.acquire(url, cast("WebClient", _Client()))
    assert path is not None
    return path


async def _bytes_of(store: ResourceStore, internal: str) -> bytes:
    found = await store.get_by_url_hash(internal.rsplit("/", 1)[-1])
    assert found is not None
    return found[1].read_bytes()


@pytest.mark.asyncio
async def test_scrape_crop_leaves_the_event_loop_free(
    resource_store: ResourceStore, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    seen: list[bool] = []
    monkeypatch.setattr(pipeline_mod, "crop_poster", _off_loop(crop_poster, seen))
    settings = HotSettings()
    out = await materialize_images(
        [],
        ["https://s/thumb.jpg"],
        [],
        resource_store,
        cast("WebClient", _Client()),
        settings,
        tmp_path,
        content_type=ContentType.CENSORED,
    )
    assert seen == [True]
    source = await _source(resource_store, "https://s/thumb.jpg")
    crop_poster(
        source,
        tmp_path / "expected.jpg",
        poster_ratio=settings.scraping.poster_ratio,
        jpeg_quality=settings.scraping.jpeg_quality,
    )
    assert await _bytes_of(resource_store, out.poster_urls[0]) == (tmp_path / "expected.jpg").read_bytes()


@pytest.mark.asyncio
async def test_manual_and_cover_crops_leave_the_event_loop_free(
    resource_store: ResourceStore, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    seen: list[bool] = []
    monkeypatch.setattr(pipeline_mod, "crop_box", _off_loop(crop_box, seen))
    monkeypatch.setattr(pipeline_mod, "crop_poster", _off_loop(crop_poster, seen))
    settings = HotSettings.model_validate({"scraping": {"verify_cover": False}})
    client = cast("WebClient", _Client())
    box = (10, 20, 400, 500)

    manual = await manual_crop_image(
        "https://s/a.jpg", box, resource_store, client, settings, tmp_path, subject="封面图"
    )
    cover = await crop_poster_from_cover("https://s/b.jpg", resource_store, client, settings, ContentType.CENSORED)

    assert seen == [True, True]
    assert cover is not None
    quality = settings.scraping.jpeg_quality
    crop_box(await _source(resource_store, "https://s/a.jpg"), tmp_path / "box.jpg", box, jpeg_quality=quality)
    crop_poster(
        await _source(resource_store, "https://s/b.jpg"),
        tmp_path / "poster.jpg",
        poster_ratio=settings.scraping.poster_ratio,
        jpeg_quality=quality,
    )
    assert await _bytes_of(resource_store, manual) == (tmp_path / "box.jpg").read_bytes()
    assert await _bytes_of(resource_store, cover) == (tmp_path / "poster.jpg").read_bytes()


# --- 超分成品清理不在事件循环上遍历 ---


@pytest.mark.asyncio
async def test_purging_orphan_products_walks_off_the_event_loop(
    resource_store: ResourceStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    orphan = resource_store.sr_dir / "ab" / "old.jpg"
    orphan.parent.mkdir(parents=True)
    orphan.write_bytes(b"12345")
    seen: list[bool] = []
    monkeypatch.setattr(resource_store_mod.os, "walk", _off_loop(os.walk, seen))

    assert await resource_store.purge_orphan_products(min_age_seconds=0) == (1, 5)
    assert seen == [True]
    assert not orphan.exists()


# --- 找派生图不整表读 ---


@pytest.mark.asyncio
async def test_derived_dependents_does_not_read_the_whole_table(
    resource_store: ResourceStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def producer(dest: Path) -> bool:
        dest.write_bytes(b"x")
        return True

    wanted = [await resource_store.acquire_derived("https://s/a.jpg", "crop", a, producer) for a in ("0.7", "box:1")]
    await resource_store.acquire_derived("https://s/other.jpg", "crop", "0.7", producer)
    await resource_store.acquire_derived("https://s/a.jpg", "other", "0.7", producer)

    async def refuse(page: int = 0) -> list[Any]:
        raise AssertionError("整表读取")

    monkeypatch.setattr(resource_store, "list_all", refuse)
    found = await resource_store.derived_dependents("https://s/a.jpg")

    assert sorted(r.url for r in found) == sorted(r.url for r in wanted if r is not None)
    assert {r.url for r in found} == {derived_locator("https://s/a.jpg", "crop", a) for a in ("0.7", "box:1")}


# --- DMM DVD 封面记忆写不进要有日志 ---


def test_dvd_cover_memory_logs_a_failed_write(tmp_path: Path) -> None:
    memory = DvdCoverMemory(tmp_path / "missing")
    with capture_logs() as logs:
        memory.put("k", {"state": "missing"})
    assert [e["log_level"] for e in logs if "not saved" in e["event"]] == ["warning"]
    assert memory.get("k") == {"state": "missing"}


# --- fsops: 没有库根时不删目录 ---


def test_removing_a_directory_without_a_library_root_is_refused(tmp_path: Path) -> None:
    folder = tmp_path / "ABC-123.nfo"
    folder.mkdir()
    (folder / "keep.txt").write_bytes(b"1")

    for own in (False, True):
        with pytest.raises(IsADirectoryError, match="库根"):
            fsops.remove(folder, own_new_file=own)
    assert (folder / "keep.txt").read_bytes() == b"1"
    assert not (tmp_path / ".amane_trash").exists()


@pytest.mark.skipif(sys.platform != "win32", reason="目录交接点只有 Windows 有")
def test_removing_a_junction_without_a_library_root_moves_the_link_to_trash(tmp_path: Path) -> None:
    target = tmp_path / "target"
    target.mkdir()
    (target / "keep.txt").write_bytes(b"1")
    link = tmp_path / "links" / "j"
    link.parent.mkdir()
    make_junction(link, target)

    fsops.remove(link)

    assert not os.path.lexists(link)
    assert (target / "keep.txt").read_bytes() == b"1"
    assert [os.path.lexists(p) for p in (link.parent / ".amane_trash").rglob("j")] == [True]


# --- 拒收记录: 读坏不覆盖原文件, 写失败不丢改动 ---

_FILE = "image_rejections.json"


def _note(ledger: RejectionLedger, url: str) -> None:
    ledger.note(url, "source_gone", "r")


def _saved(data_dir: Path) -> set[str]:
    return set(json.loads((data_dir / _FILE).read_text(encoding="utf-8")))


@pytest.mark.parametrize("content", ["{not json", "[1, 2]"])
def test_broken_rejections_file_is_kept_aside(tmp_path: Path, content: str) -> None:
    (tmp_path / _FILE).write_text(content, encoding="utf-8")
    _note(RejectionLedger(tmp_path), "https://s/new.jpg")

    assert [p.read_text(encoding="utf-8") for p in tmp_path.glob(f"{_FILE}.*.bad")] == [content]
    assert _saved(tmp_path) == {"https://s/new.jpg"}


def test_one_bad_rejection_does_not_drop_the_others(tmp_path: Path) -> None:
    _note(RejectionLedger(tmp_path), "https://s/good.jpg")
    raw = json.loads((tmp_path / _FILE).read_text(encoding="utf-8"))
    raw["https://s/bad.jpg"] = {"nonsense": 1}
    content = json.dumps(raw)
    (tmp_path / _FILE).write_text(content, encoding="utf-8")

    ledger = RejectionLedger(tmp_path)
    assert ledger.lookup("https://s/good.jpg") is not None
    _note(ledger, "https://s/new.jpg")

    assert _saved(tmp_path) == {"https://s/good.jpg", "https://s/new.jpg"}
    assert [p.read_text(encoding="utf-8") for p in tmp_path.glob(f"{_FILE}.*.bad")] == [content]


@pytest.mark.parametrize("content", ["{not json", '{"https://s/bad.jpg": {"nonsense": 1}}'])
def test_restarting_on_a_broken_rejections_file_keeps_one_copy(tmp_path: Path, content: str) -> None:
    (tmp_path / _FILE).write_text(content, encoding="utf-8")

    for _ in range(3):
        RejectionLedger(tmp_path)

    assert [p.read_text(encoding="utf-8") for p in tmp_path.glob(f"{_FILE}.*.bad")] == [content]
    assert _saved(tmp_path) == set()


def test_temporarily_unreadable_rejections_are_not_overwritten(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    first = RejectionLedger(tmp_path)
    _note(first, "https://s/old.jpg")
    _note(first, "https://s/forgotten.jpg")
    real = Path.read_text
    locked = True

    def read_text(self: Path, *args: Any, **kwargs: Any) -> str:
        if locked and self.name == _FILE:
            raise PermissionError("locked")
        return real(self, *args, **kwargs)

    monkeypatch.setattr(Path, "read_text", read_text)
    ledger = RejectionLedger(tmp_path)
    ledger.forget("https://s/forgotten.jpg")
    _note(ledger, "https://s/new.jpg")
    locked = False
    assert _saved(tmp_path) == {"https://s/old.jpg", "https://s/forgotten.jpg"}

    ledger.flush()

    assert _saved(tmp_path) == {"https://s/old.jpg", "https://s/new.jpg"}


def test_failed_rejections_write_is_retried_on_next_flush(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    ledger = RejectionLedger(tmp_path)
    with monkeypatch.context() as patched:

        def replace(self: Path, target: Path) -> Path:
            raise OSError("disk full")

        patched.setattr(Path, "replace", replace)
        _note(ledger, "https://s/a.jpg")
    assert not (tmp_path / _FILE).exists()

    ledger.flush()  # 退出时的那一次

    assert _saved(tmp_path) == {"https://s/a.jpg"}


# --- NFO 备份: 列出后消失的备份不让请求失败 ---


@pytest.mark.parametrize("vanishing", ["extra", "first"])
@pytest.mark.asyncio
async def test_backup_vanishing_while_listing(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, vanishing: str) -> None:
    video = tmp_path / "ABC-123.mp4"
    (tmp_path / "ABC-123.nfo").write_text("now", encoding="utf-8")
    first = tmp_path / "ABC-123.nfo.bak"
    first.write_text("first", encoding="utf-8")
    kept = tmp_path / "ABC-123.nfo.111111111111.bak"
    kept.write_text("kept", encoding="utf-8")
    other = tmp_path / "ABC-123.nfo.222222222222.bak"
    other.write_text("other", encoding="utf-8")
    victim = first if vanishing == "first" else other
    real = nfo_backup._sha256

    def sha256(path: Path) -> str | None:
        victim.unlink(missing_ok=True)  # 列出之后、读时间之前被删
        return real(path)

    monkeypatch.setattr(nfo_backup, "_sha256", sha256)

    times = await nfo_backup.nfo_backup_times(video)

    assert times is not None
    assert len(times) == 2


# --- movie.nfo: 来源改写后按标记同步 (删除才要求内容一致) ---


@pytest.mark.asyncio
async def test_marked_copy_follows_the_rewritten_source(tmp_path: Path, outputs_store: None) -> None:
    folder = tmp_path / "lib" / "ABC-123"
    folder.mkdir(parents=True)
    (folder / "ABC-123-trailer.mp4").write_bytes(b"t")
    source = folder / "ABC-123.nfo"
    source.write_text("<movie>\n  <title>old</title>\n</movie>\n", encoding="utf-8")
    await ensure_movie_nfo(folder / "ABC-123.mp4", trailer_pattern="-trailer", library_root=folder.parent)
    assert (folder / MOVIE_NFO_NAME).is_file()
    source.write_text("<movie>\n  <title>new</title>\n</movie>\n", encoding="utf-8")

    result = sync_after_write(source, library_root=folder.parent)

    assert result is not None and result.outcome is MirrorOutcome.WRITTEN
    assert "<title>new</title>" in (folder / MOVIE_NFO_NAME).read_text(encoding="utf-8")


# --- 库文件夹是空的时不能确认「已不在」 ---


def test_missing_target_under_an_empty_root_is_not_confirmed(tmp_path: Path) -> None:
    """盘没挂上时挂载点就是一个空目录: 不能按「已不在」让调用方删库内记录."""
    root = tmp_path / "lib"
    root.mkdir()

    outcome = delete_target.sync(root / "a.mkv", library_root=root)

    assert outcome.status == "failed"
    assert "库文件夹为空" in (outcome.error or "")
    assert outcome.code == "empty_root"


@pytest.mark.asyncio
async def test_cancelled_delete_keeps_rows_under_an_empty_root(
    repo: Repository, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "lib"
    root.mkdir()
    handler = DeleteHandler(repo, InventoryStore())
    dropped: list[list[Path]] = []

    async def delete_rows(repo: object, video_info: object, library_id: int, targets: list[Path], moved: object) -> int:
        dropped.append(list(targets))
        return 0

    monkeypatch.setattr(delete_handler, "delete_index_rows", delete_rows)

    await handler._drop_moved_rows(1, root, [root / "a.mkv"], None)

    assert dropped in ([], [[]])


# --- DUGA: 读不出图不记成「不是同一张」 ---


class _Store:
    def __init__(self, path: Path) -> None:
        self.path = path

    async def acquire(self, url: str, client: object, **kwargs: object) -> Path:
        return self.path


@pytest.mark.asyncio
async def test_unreadable_cover_is_not_recorded_as_a_different_picture(tmp_path: Path) -> None:
    current = tmp_path / "current.jpg"
    Image.new("RGB", (800, 538), "red").save(current)
    candidate = tmp_path / "candidate.jpg"
    Image.linear_gradient("L").resize((1000, 672)).convert("RGB").save(candidate)
    data = candidate.read_bytes()
    candidate.write_bytes(data[: len(data) // 2])  # 文件头还在 (量得出尺寸), 解不出图

    pick, notes = await larger_cover(
        ["https://pic.duga.jp/a.jpg"],
        ("https://s/current.jpg", current, (800, 538)),
        cast("ResourceStore", _Store(candidate)),
        cast("WebClient", object()),
    )

    assert pick is None
    assert len(notes) == 1 and notes[0].startswith("duga_cover:rejected:unreadable:1000x672:")
    assert any(part in notes[0] for part in RULE_SENSITIVE_RESULTS)  # 规则升版时重比


@pytest.mark.asyncio(loop_scope="function")
@pytest.mark.parametrize("readable", [False, True])
async def test_cancel_under_an_empty_root_leaves_the_intent_for_recovery(
    repo: Repository, tmp_path: Path, intents: None, readable: bool
) -> None:
    """对照: 库根读得出时照常删行、意图完结."""
    root = tmp_path / "lib"
    root.mkdir()
    if readable:
        (root / "other.txt").write_bytes(b"1")
    lib = await repo.create_library(name="t", path=str(root), write_nfo=False)
    assert lib.id is not None
    gone = root / "a.mkv"
    row = await repo.create_media_file(lib.id, path=str(gone), number="ABC-1")
    assert row.id is not None
    token = op_intents.begin("delete", library_id=lib.id, root=str(root), targets=[str(gone)])

    await DeleteHandler(repo, InventoryStore())._drop_moved_rows(lib.id, root, [gone], token)
    assert len(op_intents.pending()) == (0 if readable else 1)

    await recover_interrupted_ops(repo)

    assert (await repo.get_media_file(row.id) is None) is readable
    assert [bool(r.get("offline")) for r in op_intents.pending()] == ([] if readable else [True])


@pytest.mark.asyncio(loop_scope="function")
async def test_cancel_after_the_root_turns_empty_keeps_every_row(
    repo: Repository, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, intents: None
) -> None:
    root = tmp_path / "lib"
    root.mkdir()
    lib = await repo.create_library(name="t", path=str(root), write_nfo=False)
    assert lib.id is not None
    files = [root / "a.mkv", root / "b.mkv", root / "c.mkv"]
    rows: list[int] = []
    for number, path in enumerate(files):
        path.write_bytes(b"x")
        row = await repo.create_media_file(lib.id, path=str(path), number=f"ABC-{number}")
        assert row.id is not None
        rows.append(row.id)
    store = InventoryStore()
    inventory = _explicit_inventory(lib.id, root, [_file_entry(path) for path in files])
    store.put(inventory)
    real = delete_handler._delete_noting
    calls: list[Path] = []

    async def cancelled_on_third(path: Path, *args: Any) -> Any:
        calls.append(path)
        if len(calls) < 3:
            return await real(path, *args)
        monkeypatch.setattr(presence, "probe_root", lambda _root: presence.RootState.EMPTY)
        raise asyncio.CancelledError

    monkeypatch.setattr(delete_handler, "_delete_noting", cancelled_on_third)

    with pytest.raises(asyncio.CancelledError):
        await DeleteHandler(repo, store).handle(DeletePayload(library_id=lib.id, inventory_id=inventory.inventory_id))

    assert [path.exists() for path in files] == [False, False, True]
    assert [await repo.get_media_file(row) is not None for row in rows] == [True, True, True]
    assert len(op_intents.pending()) == 1


@pytest.mark.asyncio(loop_scope="function")
async def test_empty_root_failure_is_reported_as_a_task_warning(repo: Repository, tmp_path: Path) -> None:
    root = tmp_path / "lib"
    root.mkdir()
    lib = await repo.create_library(name="t", path=str(root), write_nfo=False)
    assert lib.id is not None
    gone = root / "a.mkv"
    gone.write_bytes(b"x")
    store = InventoryStore()
    inventory = _explicit_inventory(lib.id, root, [_file_entry(gone)])
    store.put(inventory)
    gone.unlink()

    result = await task_issues.run_collecting(
        DeleteHandler(repo, store), DeletePayload(library_id=lib.id, inventory_id=inventory.inventory_id)
    )

    assert result.result is not None and result.result.failed == 1
    assert [(w.code, w.count) for w in result.warnings] == [("empty_root", 1)]


# --- 回收目录: junction 按链接记账, 不碰目标 ---


@pytest.mark.skipif(sys.platform != "win32", reason="目录交接点只有 Windows 有")
def test_junction_is_recycled_as_a_link(tmp_path: Path) -> None:
    root = tmp_path / "lib"
    target = root / "target"
    target.mkdir(parents=True)
    (target / "keep.bin").write_bytes(b"x" * 10)
    link = root / "j"
    make_junction(link, target)

    gone_to = recycle(link, library_root=root, batch=RecycleBatch.start())

    batch_dir = next(p for p in (root / ".amane_trash").iterdir() if p.is_dir())
    lines = (batch_dir / BATCH_LEDGER_NAME).read_text(encoding="utf-8").splitlines()
    assert [(i.kind, i.size) for i in map(TrashLedgerItem.model_validate_json, lines)] == [("symlink", 0)]
    assert os.path.lexists(gone_to) and not os.path.lexists(link)

    purge_expired.sync(root, retention_days=1, max_bytes=0, now=datetime.now(UTC) + timedelta(days=30))

    assert (target / "keep.bin").read_bytes() == b"x" * 10


@pytest.mark.skipif(sys.platform != "win32", reason="目录交接点只有 Windows 有")
def test_removing_an_own_junction_only_removes_the_link(tmp_path: Path) -> None:
    target = tmp_path / "target"
    target.mkdir()
    (target / "keep.txt").write_bytes(b"1")
    link = tmp_path / "j"
    make_junction(link, target)

    fsops.remove(link, own_new_file=True)

    assert not os.path.lexists(link)
    assert (target / "keep.txt").read_bytes() == b"1"


# --- movie.nfo: 被人改过的副本覆盖前留底 ---


def _trashed(root: Path) -> list[str]:
    return [p.read_text(encoding="utf-8") for p in (root / ".amane_trash").rglob(MOVIE_NFO_NAME)]


async def _mirrored(tmp_path: Path) -> tuple[Path, Path, Path]:
    root = tmp_path / "lib"
    folder = root / "ABC-123"
    folder.mkdir(parents=True)
    source = folder / "ABC-123.nfo"
    source.write_text("<movie>\n  <title>old</title>\n</movie>\n", encoding="utf-8")
    await ensure_movie_nfo(folder / "ABC-123.mp4", trailer_pattern="-trailer", library_root=root)
    return root, source, folder / MOVIE_NFO_NAME


@pytest.mark.asyncio
@pytest.mark.parametrize("edited", [True, False])
async def test_only_a_hand_edited_mirror_is_kept_before_rewrite(
    tmp_path: Path, outputs_store: None, edited: bool
) -> None:
    root, source, mirror = await _mirrored(tmp_path)
    if edited:
        mirror.write_text(mirror.read_text(encoding="utf-8").replace("old", "USER EDIT"), encoding="utf-8")
    before = mirror.read_text(encoding="utf-8")
    source.write_text("<movie>\n  <title>new</title>\n</movie>\n", encoding="utf-8")

    result = sync_after_write(source, library_root=root)

    assert result is not None and result.outcome is MirrorOutcome.WRITTEN
    assert "<title>new</title>" in mirror.read_text(encoding="utf-8")
    assert _trashed(root) == ([before] if edited else [])


@pytest.mark.asyncio
async def test_failed_rewrite_puts_the_edited_mirror_back(
    tmp_path: Path, outputs_store: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    root, source, mirror = await _mirrored(tmp_path)
    before = mirror.read_text(encoding="utf-8")
    source.write_text("<movie>\n  <title>new</title>\n</movie>\n", encoding="utf-8")

    def fail(*args: object) -> None:
        raise OSError("disk full")

    monkeypatch.setattr(movie_nfo, "_write_bytes", fail)

    result = sync_after_write(source, library_root=root)

    assert result is not None and result.outcome is MirrorOutcome.FAILED
    assert "disk full" in (result.reason or "")
    assert mirror.read_text(encoding="utf-8") == before
    assert not (root / ".amane_trash").exists()  # 放回后空批次不留


@pytest.mark.asyncio
async def test_kept_copies_share_one_batch(tmp_path: Path, outputs_store: None) -> None:
    root, source, mirror = await _mirrored(tmp_path)
    for index in range(2):
        mirror.write_text(mirror.read_text(encoding="utf-8") + f"<!-- edit {index} -->\n", encoding="utf-8")
        source.write_text(f"<movie>\n  <title>{index}</title>\n</movie>\n", encoding="utf-8")
        sync_after_write(source, library_root=root)

    batches = [p for p in (root / ".amane_trash").iterdir() if p.is_dir()]
    assert len(batches) == 1 and len(list(batches[0].rglob("movie*.nfo"))) == 2


@pytest.mark.asyncio
@pytest.mark.parametrize("broken", ["off", "closed", "read_fails"])
async def test_unavailable_manifest_leaves_the_mirror_alone(
    tmp_path: Path, outputs_store: None, monkeypatch: pytest.MonkeyPatch, broken: str
) -> None:
    root, source, mirror = await _mirrored(tmp_path)
    before = mirror.read_text(encoding="utf-8")
    source.write_text("<movie>\n  <title>new</title>\n</movie>\n", encoding="utf-8")
    store = OutputsStore(None if broken == "off" else tmp_path / "_data" / "outputs.db")
    if broken == "closed":
        store.close()
    elif broken == "read_fails":

        def fail(key: str) -> None:
            raise DatabaseUnavailable("broken")

        monkeypatch.setattr(store, "current_row", fail)
    warned: list[str] = []
    monkeypatch.setattr(task_issues, "warn", lambda step, *args, **kwargs: warned.append(step))
    previous = set_outputs(store)
    try:
        result = sync_after_write(source, library_root=root)
    finally:
        set_outputs(previous)
        store.close()

    assert result is not None and result.outcome is MirrorOutcome.FAILED
    assert mirror.read_text(encoding="utf-8") == before
    assert not (root / ".amane_trash").exists()
    assert warned == ["同步 movie.nfo 副本"]


@pytest.mark.asyncio
async def test_unrecorded_own_copies_do_not_pile_up(
    tmp_path: Path, outputs_store: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    """清单写得开事务、插入那一步却失败: 自己写的副本靠内存记着, 不再每次多留一份."""

    def fail(rows: object) -> None:
        raise OSError("disk full")

    monkeypatch.setattr(get_outputs(), "append", fail)
    root, source, _ = await _mirrored(tmp_path)
    for title in ("a", "b"):
        source.write_text(f"<movie>\n  <title>{title}</title>\n</movie>\n", encoding="utf-8")
        result = sync_after_write(source, library_root=root)
        assert result is not None and result.outcome is MirrorOutcome.WRITTEN

    assert _trashed(root) == []


@pytest.mark.asyncio
async def test_kept_copy_outside_a_library_is_ignored_and_registered(tmp_path: Path, outputs_store: None) -> None:
    configure_side_trash(tmp_path / "side.txt")
    try:
        _, source, mirror = await _mirrored(tmp_path)
        mirror.write_text(mirror.read_text(encoding="utf-8").replace("old", "USER EDIT"), encoding="utf-8")
        source.write_text("<movie>\n  <title>new</title>\n</movie>\n", encoding="utf-8")

        result = sync_after_write(source)

        trash = mirror.parent / ".amane_trash"
        assert result is not None and result.outcome is MirrorOutcome.WRITTEN
        assert (trash / ".ignore").is_file()
        assert side_trash_dirs() == [trash]
    finally:
        configure_side_trash(None)


# --- NFO 还原: 备份挪不过来时现有 NFO 与备份都还在原处 ---


@pytest.mark.asyncio
async def test_failed_nfo_restore_keeps_both_files(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    video = tmp_path / "ABC-123.mp4"
    nfo = tmp_path / "ABC-123.nfo"
    nfo.write_text("now", encoding="utf-8")
    backup = tmp_path / "ABC-123.nfo.bak"
    backup.write_text("first", encoding="utf-8")
    real = fsops.rename

    def rename(source: Path, dest: Path) -> None:
        if source == backup:
            raise PermissionError("locked")
        real(source, dest)

    monkeypatch.setattr(fsops, "rename", rename)

    outcome = await nfo_backup.restore_nfo_backup(video, library_root=tmp_path)

    assert outcome is nfo_backup.RestoreOutcome.FAILED
    assert (nfo.read_text(encoding="utf-8"), backup.read_text(encoding="utf-8")) == ("now", "first")


# --- 清空回收目录: 混进 junction 只删链接 ---


@pytest.mark.skipif(sys.platform != "win32", reason="目录交接点只有 Windows 有")
@pytest.mark.parametrize("place", ["top", "batch", "nested"])
def test_clearing_the_trash_removes_a_junction_as_a_link(tmp_path: Path, place: str) -> None:
    root = tmp_path / "lib"
    target = root / "target"
    target.mkdir(parents=True)
    (target / "keep.bin").write_bytes(b"x")
    trash = root / ".amane_trash"
    if place == "top":
        trash.mkdir()
        link = child = trash / "j"
        make_junction(link, target)
    else:
        source = root / "work"
        link = root / "j" if place == "batch" else source / "j"
        link.parent.mkdir(parents=True, exist_ok=True)
        make_junction(link, target)
        recycle(link if place == "batch" else source, library_root=root, batch=RecycleBatch.start())
        child = next(p for p in trash.iterdir() if p.is_dir())

    outcome = delete_target.sync(child, library_root=root)

    assert outcome.status == "deleted", outcome.error
    assert not os.path.lexists(child)
    assert (target / "keep.bin").read_bytes() == b"x"


# --- 回收目录里的卷挂载点: 拒绝, 不悄悄撤掉挂载 ---


@pytest.mark.skipif(sys.platform != "win32", reason="目录交接点只有 Windows 有")
@pytest.mark.parametrize("place", ["top", "batch", "nested"])
def test_clearing_the_trash_refuses_a_volume_mount(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, place: str) -> None:
    root = tmp_path / "lib"
    target = root / "target"
    target.mkdir(parents=True)
    (target / "keep.bin").write_bytes(b"x")
    trash = root / ".amane_trash"
    entry = {"top": trash, "batch": trash / "b", "nested": trash / "b" / "d"}[place] / "j"
    entry.parent.mkdir(parents=True)
    make_junction(entry, target)
    monkeypatch.setattr("amane.library.fsops.is_volume_mount", lambda path: Path(path).name == "j")
    monkeypatch.setattr("amane.library.delete.is_volume_mount", lambda path: Path(path).name == "j")

    outcome = delete_target.sync(entry if place == "top" else trash / "b", library_root=root)

    assert outcome.status == "failed"
    assert os.path.lexists(entry)
    assert (target / "keep.bin").read_bytes() == b"x"
    with pytest.raises(OSError, match="挂载"):
        fsops.rmtree_nofollow(next(trash.rglob("j")).parent)
    assert list(trash.rglob("j"))


@pytest.mark.skipif(sys.platform != "win32", reason="目录交接点只有 Windows 有")
def test_junction_target_is_not_taken_for_a_volume_mount(tmp_path: Path) -> None:
    target = tmp_path / "target"
    target.mkdir()
    link = tmp_path / "j"
    make_junction(link, target)

    assert not is_volume_mount(link)
    fsops.rmtree_nofollow(link)
    assert target.is_dir() and not os.path.lexists(link)


@pytest.mark.parametrize(
    ("target", "expected"),
    [
        ("\\\\?\\Volume{0f6a}\\", True),
        ("\\\\?\\E:\\", False),
        (OSError("denied"), None),
        (ValueError("other tag"), False),
    ],
)
def test_volume_mount_is_told_by_the_link_target(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, target: str | Exception, expected: bool | None
) -> None:
    def readlink(path: object, **kwargs: object) -> str:
        if isinstance(target, Exception):
            raise target
        return target

    monkeypatch.setattr(os, "readlink", readlink)

    if expected is None:  # 读不出: 拒绝删除, 理由照实写, 不说成卷挂载点
        with pytest.raises(OSError, match="denied"):
            is_volume_mount(tmp_path / "j")
        with pytest.raises(OSError, match="读不出链接目标"):
            fsops.refuse_volume_mount(tmp_path / "j")
    else:
        assert is_volume_mount(tmp_path / "j") is expected


# --- 删目录树: 名称代理目录只删入口 ---


@pytest.mark.skipif(sys.platform != "win32", reason="名称代理目录只有 Windows 有")
def test_removing_a_tree_does_not_enter_a_name_surrogate_directory(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """既不是挂载点也不是符号链接的名称代理目录 (WCI 等) 本机造不出来, 打桩: ``rmdir`` 只摘掉入口, 内容还在目标处."""
    tree = tmp_path / "tree"
    surrogate = tree / "a" / "surrogate"
    surrogate.mkdir(parents=True)
    (surrogate / "keep.bin").write_bytes(b"x")
    target = tmp_path / "target"
    real_rmdir = Path.rmdir

    def rmdir(path: Path) -> None:
        if path.name == "surrogate":
            path.rename(target)
        else:
            real_rmdir(path)

    def readlink(path: object, **kwargs: object) -> str:
        raise ValueError("not a symbolic link")

    ino = surrogate.lstat().st_ino
    monkeypatch.setattr(fsops, "is_name_surrogate", lambda st: st.st_ino == ino)
    monkeypatch.setattr(os, "readlink", readlink)
    monkeypatch.setattr(Path, "rmdir", rmdir)

    fsops.rmtree_nofollow(tree)

    assert not tree.exists()
    assert (target / "keep.bin").read_bytes() == b"x"


def test_removing_a_plain_nested_tree_leaves_nothing(tmp_path: Path) -> None:
    tree = tmp_path / "tree"
    (tree / "a" / "b" / "empty").mkdir(parents=True)
    (tree / "a" / "b" / "f.bin").write_bytes(b"x")
    (tree / "top.txt").write_bytes(b"y")

    fsops.rmtree_nofollow(tree)

    assert not tree.exists()


def test_removing_a_tree_skips_entries_that_disappear(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    tree = tmp_path / "tree"
    (tree / "a").mkdir(parents=True)
    (tree / "a" / "gone.bin").write_bytes(b"x")
    real_unlink = Path.unlink

    def unlink(path: Path, missing_ok: bool = False) -> None:
        real_unlink(path, missing_ok=missing_ok)
        if path.name == "gone.bin":  # 别人先删掉了
            raise FileNotFoundError(path)

    monkeypatch.setattr(Path, "unlink", unlink)

    fsops.rmtree_nofollow(tree)

    assert not tree.exists()


@pytest.mark.skipif(sys.platform != "win32", reason="目录交接点只有 Windows 有")
@pytest.mark.parametrize("place", ["top", "nested"])
def test_data_usage_removal_refuses_a_volume_mount(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, place: str) -> None:
    target = tmp_path / "target"
    target.mkdir()
    (target / "keep.bin").write_bytes(b"x")
    root = tmp_path / "data"
    link = root / ("j" if place == "top" else "d/j")
    link.parent.mkdir(parents=True)
    make_junction(link, target)
    monkeypatch.setattr("amane.library.fsops.is_volume_mount", lambda path: Path(path).name == "j")

    with pytest.raises(OSError, match="挂载"):
        remove_entry(link if place == "top" else root / "d", root)

    assert os.path.lexists(link)
    assert (target / "keep.bin").read_bytes() == b"x"


@pytest.mark.skipif(sys.platform != "win32", reason="目录交接点只有 Windows 有")
def test_deleting_a_junction_in_the_trash_is_refused_when_its_target_cannot_be_read(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "lib"
    target = root / "target"
    target.mkdir(parents=True)
    (target / "keep.bin").write_bytes(b"x")
    link = root / ".amane_trash" / "j"
    link.parent.mkdir()
    make_junction(link, target)

    def readlink(path: object, **kwargs: object) -> str:
        raise OSError("denied")

    monkeypatch.setattr(os, "readlink", readlink)

    outcome = delete_target.sync(link, library_root=root)

    assert outcome.status == "failed"
    assert "cannot read the link target" in (outcome.error or "")
    assert os.path.lexists(link)
    assert (target / "keep.bin").read_bytes() == b"x"


@pytest.mark.skipif(sys.platform != "win32", reason="目录交接点只有 Windows 有")
def test_removing_a_tree_goes_on_when_a_junction_vanishes_during_the_mount_check(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    target = tmp_path / "target"
    target.mkdir()
    tree = tmp_path / "tree"
    tree.mkdir()
    link = tree / "j"
    make_junction(link, target)

    def vanish(path: Path) -> bool:
        path.rmdir()  # 别人先摘掉了
        raise FileNotFoundError(path)

    monkeypatch.setattr(fsops, "is_volume_mount", vanish)

    fsops.rmtree_nofollow(tree)

    assert not tree.exists()
    assert target.is_dir()


@pytest.mark.skipif(sys.platform != "win32", reason="目录交接点只有 Windows 有")
def test_a_junction_is_recognised_from_the_one_lstat(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """再查一次是不是链接出错时 (``is_name_surrogate_dir`` 返回假), 不能顺着 junction 删进去."""
    target = tmp_path / "target"
    target.mkdir()
    (target / "keep.bin").write_bytes(b"x")
    tree = tmp_path / "tree"
    (tree / "d").mkdir(parents=True)
    make_junction(tree / "d" / "j", target)
    monkeypatch.setattr(fsops, "is_name_surrogate_dir", lambda path: False)

    fsops.rmtree_nofollow(tree)

    assert not tree.exists()
    assert (target / "keep.bin").read_bytes() == b"x"
