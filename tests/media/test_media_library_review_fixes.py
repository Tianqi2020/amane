"""裁切不卡事件循环, 以及媒体 / 片库里几处读不到、写不进、读不出时的处理."""

from __future__ import annotations

import asyncio
import json
import os
import sys
import threading
from pathlib import Path
from typing import TYPE_CHECKING, Any, cast

import pytest
from PIL import Image
from structlog.testing import capture_logs

from amane.config import HotSettings
from amane.enums import DownloadableResource
from amane.handlers import DeleteHandler
from amane.library import InventoryStore, delete_target, fsops
from amane.media import ResourceStore, derived_locator, manual_crop_image, materialize_images, nfo_backup
from amane.media import pipeline as pipeline_mod
from amane.media import resource_store as resource_store_mod
from amane.media.dmm_dvd_cover import DvdCoverMemory
from amane.media.duga_cover import larger_cover
from amane.media.images import crop_box, crop_poster
from amane.media.movie_nfo import MOVIE_NFO_NAME, MirrorOutcome, ensure_movie_nfo, sync_after_write
from amane.media.pipeline import crop_poster_from_cover
from amane.media.rejections import RejectionLedger
from amane.parsing import ContentType
from tests.helpers import make_junction

if TYPE_CHECKING:
    from collections.abc import Callable

    from amane.db.repository import Repository
    from amane.net.http import WebClient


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
        "ABC-001",
        ["https://s/thumb.jpg"],
        [],
        [],
        [],
        [DownloadableResource.thumb, DownloadableResource.poster],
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
async def test_marked_copy_follows_the_rewritten_source(tmp_path: Path) -> None:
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
    assert "空的" in (outcome.error or "")


@pytest.mark.asyncio
async def test_cancelled_delete_keeps_rows_under_an_empty_root(
    repo: Repository, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "lib"
    root.mkdir()
    handler = DeleteHandler(repo, InventoryStore())
    dropped: list[list[Path]] = []

    async def delete_rows(library_id: int, targets: list[Path], moved: object = ()) -> int:
        dropped.append(list(targets))
        return 0

    monkeypatch.setattr(handler, "_delete_index_rows", delete_rows)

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
