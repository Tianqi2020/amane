"""预告片本机缓存: 落盘后记位置, 到期 / 超门槛只删本机文件; 文件丢失保留记录, 重下更新原行."""

import asyncio
import sys
from collections.abc import Callable, Coroutine, Iterator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import TYPE_CHECKING, Any, cast

import pytest

from amane.config.manager import HotSettings, ScrapingConfig
from amane.db.models import MediaFileStatus
from amane.library.journal import ChangeJournal, JournalOp, set_journal
from amane.media import ResourceStore, trailer_retention
from amane.media.resource_store import LOCAL_MISSING, LOCAL_OFFLOADED, LOCAL_PRESENT, UpscaleOutcome
from amane.media.trailer_retention import (
    cancel_background_sweeps,
    count_existing_films,
    reset_sweep_throttle,
    schedule_trailer_sweep,
    sweep_placed_trailers,
    sweep_placed_trailers_for,
)
from amane.net.http import WebClient
from tests.helpers import make_junction, requires_symlink

if TYPE_CHECKING:
    from amane.db.repository import Repository

URL = "https://s/trailer.mp4"


class _Client:
    def __init__(self, content: bytes = b"video-bytes") -> None:
        self.content = content
        self.downloads = 0

    async def download(self, url: str, dest: Path, **_kwargs: object) -> bool:
        self.downloads += 1
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_bytes(self.content)
        return True


async def _place(store: ResourceStore, tmp_path: Path, *, library_bytes: bytes | None = b"video-bytes") -> Path:
    client = _Client()
    assert await store.acquire(URL, cast("WebClient", client)) is not None
    lib = tmp_path / "lib" / "trailer.mp4"
    lib.parent.mkdir(parents=True, exist_ok=True)
    if library_bytes is not None:
        lib.write_bytes(library_bytes)
    assert await store.mark_placed(URL, lib)
    return lib


def _counter(n: int):
    async def count() -> int:
        return n

    return count


class TestSweep:
    @pytest.mark.asyncio
    async def test_not_due_keeps_everything(self, resource_store: ResourceStore, tmp_path: Path) -> None:
        await _place(resource_store, tmp_path)
        result = await sweep_placed_trailers(
            resource_store, keep_days=3, video_threshold=10000, count_videos=_counter(5), test_mode=False
        )
        assert result.offloaded == 0
        record = await resource_store.get_by_url(URL)
        assert record is not None
        assert resource_store.full_path(record).exists()

    @pytest.mark.asyncio
    async def test_due_by_age_offloads_file_keeps_record(self, resource_store: ResourceStore, tmp_path: Path) -> None:
        lib = await _place(resource_store, tmp_path)
        before = await resource_store.get_by_url(URL)
        assert before is not None
        result = await sweep_placed_trailers(
            resource_store,
            keep_days=3,
            video_threshold=10000,
            count_videos=_counter(5),
            test_mode=False,
            now=datetime.now(UTC) + timedelta(days=3, minutes=1),
        )
        assert result.offloaded == 1
        assert result.freed_bytes == len(b"video-bytes")
        after = await resource_store.get_by_url(URL)
        assert after is not None
        assert not resource_store.full_path(after).exists()
        assert after.url == URL
        assert after.content_hash == before.content_hash
        assert after.downloaded_at == before.downloaded_at
        assert after.meta["local"]["state"] == LOCAL_OFFLOADED
        assert after.meta["local"]["reason"] == "placed_age"
        assert lib.read_bytes() == b"video-bytes"  # 库里的不动

    @pytest.mark.asyncio
    async def test_over_threshold_offloads_immediately(self, resource_store: ResourceStore, tmp_path: Path) -> None:
        await _place(resource_store, tmp_path)
        result = await sweep_placed_trailers(
            resource_store, keep_days=3, video_threshold=100, count_videos=_counter(101), test_mode=False
        )
        assert result.offloaded == 1
        record = await resource_store.get_by_url(URL)
        assert record is not None
        assert record.meta["local"]["reason"] == "library_size"

    @pytest.mark.asyncio
    async def test_threshold_is_strictly_greater(self, resource_store: ResourceStore, tmp_path: Path) -> None:
        await _place(resource_store, tmp_path)
        result = await sweep_placed_trailers(
            resource_store, keep_days=3, video_threshold=100, count_videos=_counter(100), test_mode=False
        )
        assert result.offloaded == 0

    @pytest.mark.asyncio
    async def test_test_mode_skips_everything(self, resource_store: ResourceStore, tmp_path: Path) -> None:
        await _place(resource_store, tmp_path)
        result = await sweep_placed_trailers(
            resource_store,
            keep_days=0,
            video_threshold=0,
            count_videos=_counter(10**6),
            test_mode=True,
            now=datetime.now(UTC) + timedelta(days=30),
        )
        assert result.skipped_reason == "test_mode"
        assert result.offloaded == 0
        record = await resource_store.get_by_url(URL)
        assert record is not None
        assert resource_store.full_path(record).exists()

    @pytest.mark.parametrize("library_bytes", [None, b"other-size-bytes"], ids=["library-copy-gone", "size-differs"])
    @pytest.mark.asyncio
    async def test_library_copy_not_verified_keeps_local(
        self, resource_store: ResourceStore, tmp_path: Path, library_bytes: bytes | None
    ) -> None:
        await _place(resource_store, tmp_path, library_bytes=library_bytes)
        result = await sweep_placed_trailers(
            resource_store, keep_days=0, video_threshold=0, count_videos=_counter(10**6), test_mode=False
        )
        assert result.offloaded == 0
        assert result.kept == 1
        record = await resource_store.get_by_url(URL)
        assert record is not None
        assert resource_store.full_path(record).exists()

    @pytest.mark.asyncio
    async def test_unplaced_resource_never_touched(self, resource_store: ResourceStore) -> None:
        assert await resource_store.acquire(URL, cast("WebClient", _Client())) is not None
        result = await sweep_placed_trailers(
            resource_store, keep_days=0, video_threshold=0, count_videos=_counter(10**6), test_mode=False
        )
        assert result.offloaded == 0
        record = await resource_store.get_by_url(URL)
        assert record is not None
        assert resource_store.full_path(record).exists()

    @pytest.mark.asyncio
    async def test_placed_path_deduplicated_and_earliest_kept(
        self, resource_store: ResourceStore, tmp_path: Path
    ) -> None:
        lib = await _place(resource_store, tmp_path)
        first = (await resource_store.get_by_url(URL)).meta["placed"][0]["at"]  # type: ignore[union-attr]
        await resource_store.mark_placed(URL, lib)
        placed = (await resource_store.get_by_url(URL)).meta["placed"]  # type: ignore[union-attr]
        assert len(placed) == 1
        assert placed[0]["at"] == first


class TestMissingAndRedownload:
    @pytest.mark.asyncio
    async def test_missing_file_keeps_record_marked_missing(self, resource_store: ResourceStore) -> None:
        assert await resource_store.acquire(URL, cast("WebClient", _Client())) is not None
        record = await resource_store.get_by_url(URL)
        assert record is not None
        resource_store.full_path(record).unlink()

        assert await resource_store.resolve(URL) is None

        kept = await resource_store.get_by_url(URL)
        assert kept is not None
        assert kept.content_hash == record.content_hash
        assert kept.meta["local"]["state"] == LOCAL_MISSING

    @pytest.mark.asyncio
    async def test_offloaded_stays_offloaded_when_resolved(self, resource_store: ResourceStore, tmp_path: Path) -> None:
        await _place(resource_store, tmp_path)
        await resource_store.offload_local(URL, "test")
        assert await resource_store.resolve(URL) is None
        record = await resource_store.get_by_url(URL)
        assert record is not None
        assert record.meta["local"]["state"] == LOCAL_OFFLOADED

    @pytest.mark.asyncio
    async def test_redownload_updates_same_row_and_keeps_history(
        self, resource_store: ResourceStore, tmp_path: Path
    ) -> None:
        await _place(resource_store, tmp_path)
        old = await resource_store.get_by_url(URL)
        assert old is not None
        await resource_store.offload_local(URL, "test")

        client = _Client(b"new-video-bytes")
        path = await resource_store.acquire(URL, cast("WebClient", client))

        assert path is not None
        assert client.downloads == 1
        rows = [r for r in await resource_store.list_all() if r.url == URL]
        assert len(rows) == 1
        row = rows[0]
        assert row.id == old.id
        assert row.content_hash != old.content_hash
        assert row.meta["local"]["state"] == LOCAL_PRESENT
        assert len(row.meta["history"]) == 1
        assert row.meta["history"][0]["content_hash"] == old.content_hash
        assert row.meta["history"][0]["downloaded_at"] is not None
        assert not row.meta.get("placed")  # 新下载的字节尚未落盘, 旧落盘记录进了 history
        assert row.downloaded_at > old.downloaded_at

    @pytest.mark.asyncio
    async def test_failed_redownload_keeps_record(self, resource_store: ResourceStore, tmp_path: Path) -> None:
        await _place(resource_store, tmp_path)
        await resource_store.offload_local(URL, "test")

        class _Fail:
            async def download(self, *_a: object, **_k: object) -> bool:
                return False

        assert await resource_store.acquire(URL, cast("WebClient", _Fail())) is None
        record = await resource_store.get_by_url(URL)
        assert record is not None
        assert record.meta["local"]["state"] == LOCAL_OFFLOADED

    @pytest.mark.asyncio
    async def test_invalidate_still_deletes_record(self, resource_store: ResourceStore) -> None:
        assert await resource_store.acquire(URL, cast("WebClient", _Client())) is not None
        assert await resource_store.invalidate(URL) > 0
        assert await resource_store.get_by_url(URL) is None


class TestSettings:
    """设置项 ``scraping.trailer_keep_days`` / ``trailer_offload_video_threshold`` 经 ``sweep_placed_trailers_for`` 生效."""

    @staticmethod
    async def _offloaded(store: ResourceStore) -> bool:
        record = await store.get_by_url(URL)
        assert record is not None
        return not store.full_path(record).exists()

    @pytest.mark.asyncio(loop_scope="function")
    async def test_keep_days(self, resource_store: ResourceStore, repo: Repository, tmp_path: Path) -> None:
        await _place(resource_store, tmp_path)
        hot = HotSettings(scraping=ScrapingConfig(trailer_keep_days=3))
        await sweep_placed_trailers_for(resource_store, repo, hot, test_mode=False)
        assert not await self._offloaded(resource_store)  # 刚落盘, 没到 3 天

        hot = HotSettings(scraping=ScrapingConfig(trailer_keep_days=0))
        await sweep_placed_trailers_for(resource_store, repo, hot, test_mode=False)
        assert await self._offloaded(resource_store)

    @pytest.mark.asyncio(loop_scope="function")
    async def test_video_threshold(self, resource_store: ResourceStore, repo: Repository, tmp_path: Path) -> None:
        await _place(resource_store, tmp_path)
        for i in range(2):
            video = tmp_path / f"THR-{i}.mp4"
            video.write_bytes(b"v")  # 只数盘上存在的
            await repo.create_media_file(library_id=1, path=str(video), number=f"THR-{i}")

        hot = HotSettings(scraping=ScrapingConfig(trailer_keep_days=3, trailer_offload_video_threshold=2))
        await sweep_placed_trailers_for(resource_store, repo, hot, test_mode=False)
        assert not await self._offloaded(resource_store)  # 2 部, 不超过门槛 2

        hot = HotSettings(scraping=ScrapingConfig(trailer_keep_days=3, trailer_offload_video_threshold=1))
        await sweep_placed_trailers_for(resource_store, repo, hot, test_mode=False)
        assert await self._offloaded(resource_store)

    @pytest.mark.asyncio(loop_scope="function")
    async def test_skipped_media_files_not_counted(
        self, resource_store: ResourceStore, repo: Repository, tmp_path: Path
    ) -> None:
        await _place(resource_store, tmp_path)
        video = tmp_path / "SKP-1.mp4"
        video.write_bytes(b"v")
        media = await repo.create_media_file(library_id=1, path=str(video), number="SKP-1")
        assert media.id is not None
        await repo.update_media_file(media.id, status=MediaFileStatus.SKIP)
        hot = HotSettings(scraping=ScrapingConfig(trailer_keep_days=3, trailer_offload_video_threshold=0))
        await sweep_placed_trailers_for(resource_store, repo, hot, test_mode=False)
        assert not await self._offloaded(resource_store)


def _due_hot() -> HotSettings:
    return HotSettings(scraping=ScrapingConfig(trailer_keep_days=0))


async def _offloaded(store: ResourceStore) -> bool:
    record = await store.get_by_url(URL)
    assert record is not None
    return not store.full_path(record).exists()


@pytest.fixture
def idle_journal(tmp_path: Path) -> Iterator[ChangeJournal]:
    """测试模式已关 (未启用) 的账本; 用例里往账本里写条目来模拟「关了开关但还有可撤回记录」."""
    journal = ChangeJournal(tmp_path / "_journal" / "journal.jsonl")
    previous = set_journal(journal)
    yield journal
    set_journal(previous)


class TestTestModeLedger:
    """测试模式的判断看账本: 撤回不看开关, 开关关了账本里仍有可撤回记录时清理也不能动."""

    @pytest.mark.asyncio(loop_scope="function")
    async def test_ledger_entries_block_sweep_even_when_switch_is_off(
        self, resource_store: ResourceStore, repo: Repository, tmp_path: Path, idle_journal: ChangeJournal
    ) -> None:
        await _place(resource_store, tmp_path)
        idle_journal.begin(JournalOp.MOVE, path=tmp_path / "a", dest=tmp_path / "b")
        assert not idle_journal.active  # 开关是关的

        result = await sweep_placed_trailers_for(resource_store, repo, _due_hot())
        assert result is not None and result.skipped_reason == "test_mode"
        assert not await _offloaded(resource_store)

        idle_journal.clear()  # 提交 / 撤回完毕, 账本空了
        result = await sweep_placed_trailers_for(resource_store, repo, _due_hot())
        assert result is not None and result.offloaded == 1
        assert await _offloaded(resource_store)

    @pytest.mark.asyncio(loop_scope="function")
    async def test_switch_on_blocks_without_entries(
        self, resource_store: ResourceStore, repo: Repository, tmp_path: Path, idle_journal: ChangeJournal
    ) -> None:
        await _place(resource_store, tmp_path)
        idle_journal.set_active(True)
        result = await sweep_placed_trailers_for(resource_store, repo, _due_hot())
        assert result is not None and result.skipped_reason == "test_mode"
        assert not await _offloaded(resource_store)

    @pytest.mark.asyncio(loop_scope="function")
    async def test_hot_setting_blocks_even_with_inactive_journal(
        self, resource_store: ResourceStore, repo: Repository, tmp_path: Path, idle_journal: ChangeJournal
    ) -> None:
        await _place(resource_store, tmp_path)
        hot = HotSettings(scraping=ScrapingConfig(trailer_keep_days=0))
        hot.test_mode.enabled = True
        result = await sweep_placed_trailers_for(resource_store, repo, hot)
        assert result is not None and result.skipped_reason == "test_mode"

    @pytest.mark.asyncio(loop_scope="function")
    async def test_placed_in_test_mode_is_recorded_and_kept_while_ledger_open(
        self, resource_store: ResourceStore, tmp_path: Path
    ) -> None:
        client = _Client()
        assert await resource_store.acquire(URL, cast("WebClient", client)) is not None
        lib = tmp_path / "lib" / "trailer.mp4"
        lib.parent.mkdir(parents=True)
        lib.write_bytes(b"video-bytes")
        assert await resource_store.mark_placed(URL, lib, test_mode=True)
        record = await resource_store.get_by_url(URL)
        assert record is not None and record.meta["placed"][0]["test_mode"] is True

        kwargs = {"keep_days": 0, "video_threshold": 0, "count_videos": _counter(0), "test_mode": False}
        kept = await sweep_placed_trailers(resource_store, ledger_open=True, **kwargs)  # type: ignore[arg-type]
        assert kept.offloaded == 0 and kept.kept == 1
        done = await sweep_placed_trailers(resource_store, ledger_open=False, **kwargs)  # type: ignore[arg-type]
        assert done.offloaded == 1


class TestBackgroundSchedule:
    @pytest.mark.asyncio(loop_scope="function")
    async def test_runs_in_background_and_is_throttled(
        self, resource_store: ResourceStore, repo: Repository, tmp_path: Path, idle_journal: ChangeJournal
    ) -> None:
        reset_sweep_throttle()
        await _place(resource_store, tmp_path)
        task = schedule_trailer_sweep(resource_store, repo, _due_hot)
        assert task is not None
        assert schedule_trailer_sweep(resource_store, repo, _due_hot) is None  # 节流 / 上一次还没跑完
        await task
        assert await _offloaded(resource_store)
        assert schedule_trailer_sweep(resource_store, repo, _due_hot) is None  # 一小时内不再安排
        reset_sweep_throttle()
        assert schedule_trailer_sweep(resource_store, repo, _due_hot) is not None
        await asyncio.gather(*trailer_retention._background)
        reset_sweep_throttle()

    @pytest.mark.asyncio(loop_scope="function")
    async def test_failure_is_logged_not_raised(
        self, resource_store: ResourceStore, repo: Repository, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        reset_sweep_throttle()

        async def boom() -> list:
            raise RuntimeError("db gone")

        monkeypatch.setattr(resource_store, "list_placed", boom)
        task = schedule_trailer_sweep(resource_store, repo, _due_hot)
        assert task is not None
        assert await task is None
        reset_sweep_throttle()

    @pytest.mark.asyncio(loop_scope="function")
    async def test_organize_end_schedules_sweep_and_respects_ledger(
        self, repo: Repository, resource_store: ResourceStore, tmp_path: Path, idle_journal: ChangeJournal
    ) -> None:
        """整理任务结束 -> 后台清理: 账本空时清掉到期的本机预告片, 账本里还有记录时不碰."""
        from amane.handlers import OrganizeHandler, OrganizePayload

        lib_root = tmp_path / "libroot"
        lib_root.mkdir()
        lib = await repo.create_library(name="t", path=str(lib_root), write_nfo=False)
        assert lib.id is not None
        await _place(resource_store, tmp_path)
        handler = OrganizeHandler(repo, _due_hot(), resource_store)

        idle_journal.begin(JournalOp.MOVE, path=tmp_path / "a", dest=tmp_path / "b")
        reset_sweep_throttle()
        result = await handler.handle(OrganizePayload(library_id=lib.id, media_file_ids=[]))
        assert result.success is True
        await asyncio.gather(*trailer_retention._background)
        assert not await _offloaded(resource_store)

        idle_journal.clear()
        reset_sweep_throttle()
        result = await handler.handle(OrganizePayload(library_id=lib.id, media_file_ids=[]))
        assert result.success is True
        await asyncio.gather(*trailer_retention._background)
        assert await _offloaded(resource_store)
        reset_sweep_throttle()


class TestCandidatesAndLibraryCopy:
    @pytest.mark.asyncio
    async def test_list_placed_filters_in_sql(self, resource_store: ResourceStore, tmp_path: Path) -> None:
        await resource_store.acquire("https://s/plain.mp4", cast("WebClient", _Client()))
        await _place(resource_store, tmp_path)
        assert [r.url for r in await resource_store.list_placed()] == [URL]
        await resource_store.offload_local(URL, "test")
        assert await resource_store.list_placed() == []

    @requires_symlink
    @pytest.mark.asyncio
    async def test_symlink_to_local_cache_is_not_a_library_copy(
        self, resource_store: ResourceStore, tmp_path: Path
    ) -> None:
        assert await resource_store.acquire(URL, cast("WebClient", _Client())) is not None
        record = await resource_store.get_by_url(URL)
        assert record is not None
        link = tmp_path / "lib" / "trailer.mp4"
        link.parent.mkdir(parents=True)
        link.symlink_to(resource_store.full_path(record))
        assert await resource_store.mark_placed(URL, link)
        result = await sweep_placed_trailers(
            resource_store, keep_days=0, video_threshold=0, count_videos=_counter(0), test_mode=False
        )
        assert result.offloaded == 0 and result.kept == 1
        assert resource_store.full_path(record).exists()

    @pytest.mark.skipif(
        sys.platform != "win32", reason="目录联接是 Windows 专有, 不需要特权; 其它平台由符号链接用例覆盖"
    )
    @pytest.mark.asyncio
    async def test_junction_into_local_cache_is_not_a_library_copy(
        self, resource_store: ResourceStore, tmp_path: Path
    ) -> None:
        """库内目录是指向本机缓存目录的联接: 库内路径解析后就是本机文件本身, 不算库里那份 (本机上必真跑)."""
        assert await resource_store.acquire(URL, cast("WebClient", _Client())) is not None
        record = await resource_store.get_by_url(URL)
        assert record is not None
        local = resource_store.full_path(record)
        lib_dir = tmp_path / "lib"
        lib_dir.mkdir()
        make_junction(lib_dir / "cache", local.parent)
        assert await resource_store.mark_placed(URL, lib_dir / "cache" / local.name)
        assert (lib_dir / "cache" / local.name).exists()
        result = await sweep_placed_trailers(
            resource_store, keep_days=0, video_threshold=0, count_videos=_counter(0), test_mode=False
        )
        assert result.offloaded == 0 and result.kept == 1
        assert local.exists()

    @pytest.mark.asyncio
    async def test_resolve_to_local_cache_is_not_a_library_copy(
        self, resource_store: ResourceStore, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """不依赖链接权限: 让库内路径解析后等于本机缓存文件, 平台无关地覆盖这条判断."""
        lib = await _place(resource_store, tmp_path)
        record = await resource_store.get_by_url(URL)
        assert record is not None
        local_real = resource_store.full_path(record).resolve()
        original = Path.resolve

        def fake_resolve(self: Path, strict: bool = False) -> Path:
            return local_real if self == lib else original(self, strict=strict)

        monkeypatch.setattr(Path, "resolve", fake_resolve)
        result = await sweep_placed_trailers(
            resource_store, keep_days=0, video_threshold=0, count_videos=_counter(0), test_mode=False
        )
        assert result.offloaded == 0 and result.kept == 1
        assert resource_store.full_path(record).exists()


class TestFilmCount:
    @pytest.mark.asyncio(loop_scope="function")
    async def test_counts_distinct_existing_films_only(self, repo: Repository, tmp_path: Path) -> None:
        def touch(name: str) -> str:
            path = tmp_path / name
            path.write_bytes(b"v")
            return str(path)

        meta = await repo.upsert_metadata(number="CNT-001")
        assert meta.id is not None
        # 同一影片的两个分段文件只算一次
        await repo.create_media_file(library_id=1, path=touch("a-cd1.mp4"), number="CNT-001", metadata_id=meta.id)
        await repo.create_media_file(library_id=1, path=touch("a-cd2.mp4"), number="CNT-001", metadata_id=meta.id)
        await repo.create_media_file(library_id=1, path=touch("b.mp4"), number="CNT-002")
        # 弃置的、盘上已不存在 (行还没被清理) 的都不算
        skipped = await repo.create_media_file(library_id=1, path=touch("c.mp4"), number="CNT-003")
        assert skipped.id is not None
        await repo.update_media_file(skipped.id, status=MediaFileStatus.SKIP)
        await repo.create_media_file(library_id=1, path=str(tmp_path / "gone.mp4"), number="CNT-004")

        assert await count_existing_films(repo) == 2
        assert await count_existing_films(repo, stop_after=1) >= 2  # 超过门槛即可提前返回


class TestFilmCountWithoutStat:
    """给出 ``stop_after`` 时按库里状态先数上界: 不超过门槛就不碰文件系统 (媒体库在 SMB 上时不逐个 stat)."""

    @pytest.mark.asyncio(loop_scope="function")
    async def test_under_threshold_makes_no_disk_check(
        self, repo: Repository, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        import amane.media.trailer_retention as mod

        meta = await repo.upsert_metadata(number="CNT-101")
        assert meta.id is not None
        await repo.create_media_file(
            library_id=1, path=str(tmp_path / "a-cd1.mp4"), number="CNT-101", metadata_id=meta.id
        )
        await repo.create_media_file(
            library_id=1, path=str(tmp_path / "a-cd2.mp4"), number="CNT-101", metadata_id=meta.id
        )
        await repo.create_media_file(library_id=1, path=str(tmp_path / "b.mp4"), number="CNT-102")
        skipped = await repo.create_media_file(library_id=1, path=str(tmp_path / "c.mp4"), number="CNT-103")
        assert skipped.id is not None
        await repo.update_media_file(skipped.id, status=MediaFileStatus.SKIP)

        def boom(_path: str) -> object:
            raise AssertionError("不应逐个 stat")

        monkeypatch.setattr(mod, "existing_disk_path", boom)
        # 分段按影片计一次、SKIP 不计: 上界 2, 门槛 5 以内, 不碰盘.
        assert await count_existing_films(repo, stop_after=5) == 2
        assert await count_existing_films(repo, stop_after=2) == 2

    @pytest.mark.asyncio(loop_scope="function")
    async def test_over_threshold_falls_back_to_exact_disk_check(self, repo: Repository, tmp_path: Path) -> None:
        present = tmp_path / "here.mp4"
        present.write_bytes(b"v")
        await repo.create_media_file(library_id=1, path=str(present), number="CNT-201")
        # 行还在、盘上已没有 (等 CLEANUP 删行): 上界会多算, 但精确值不算它.
        await repo.create_media_file(library_id=1, path=str(tmp_path / "gone1.mp4"), number="CNT-202")
        await repo.create_media_file(library_id=1, path=str(tmp_path / "gone2.mp4"), number="CNT-203")
        # 上界 3 > 门槛 1: 改按盘上核对, 精确值 1 不超过门槛 1.
        assert await count_existing_films(repo, stop_after=1) == 1
        assert await count_existing_films(repo) == 1


class TestPurgeUnreferenced:
    @pytest.mark.asyncio
    async def test_placed_row_keeps_record_and_drops_only_local_file(
        self, resource_store: ResourceStore, tmp_path: Path
    ) -> None:
        lib = await _place(resource_store, tmp_path)
        before = await resource_store.get_by_url(URL)
        assert before is not None
        assert await resource_store.purge_unreferenced(set(), set()) == 1
        after = await resource_store.get_by_url(URL)
        assert after is not None  # 记录保留
        assert after.meta["placed"] == before.meta["placed"]
        assert after.meta["local"]["state"] == LOCAL_OFFLOADED
        assert not resource_store.full_path(after).exists()
        assert lib.read_bytes() == b"video-bytes"
        assert await resource_store.purge_unreferenced(set(), set()) == 0  # 再跑不重复处理

    @pytest.mark.asyncio
    async def test_history_and_offloaded_rows_survive(self, resource_store: ResourceStore, tmp_path: Path) -> None:
        await _place(resource_store, tmp_path)
        await resource_store.offload_local(URL, "test")
        await resource_store.acquire(URL, cast("WebClient", _Client(b"new-bytes")))  # 重下: 有 history
        record = await resource_store.get_by_url(URL)
        assert record is not None and record.meta["history"]
        await resource_store.purge_unreferenced(set(), set())
        assert await resource_store.get_by_url(URL) is not None

    @pytest.mark.asyncio
    async def test_missing_row_survives_but_plain_row_is_deleted(self, resource_store: ResourceStore) -> None:
        await resource_store.acquire("https://s/missing.mp4", cast("WebClient", _Client()))
        missing = await resource_store.get_by_url("https://s/missing.mp4")
        assert missing is not None
        resource_store.full_path(missing).unlink()
        await resource_store.resolve("https://s/missing.mp4")  # 记为 missing
        await resource_store.acquire("https://s/plain.mp4", cast("WebClient", _Client()))

        await resource_store.purge_unreferenced(set(), set())
        assert await resource_store.get_by_url("https://s/missing.mp4") is not None
        assert await resource_store.get_by_url("https://s/plain.mp4") is None

    @pytest.mark.asyncio
    async def test_live_rows_untouched(self, resource_store: ResourceStore, tmp_path: Path) -> None:
        await _place(resource_store, tmp_path)
        assert await resource_store.purge_unreferenced({URL}, set()) == 0
        assert not await _offloaded(resource_store)


class TestPurgeUnreferencedLedger:
    @pytest.mark.asyncio(loop_scope="function")
    async def test_protect_placed_leaves_placed_rows_alone(self, resource_store: ResourceStore, tmp_path: Path) -> None:
        await _place(resource_store, tmp_path)
        await resource_store.acquire("https://s/plain.mp4", cast("WebClient", _Client()))
        assert await resource_store.purge_unreferenced(set(), set(), protect_placed=True) == 1  # 只处理没落盘的那条
        assert not await _offloaded(resource_store)
        assert await resource_store.get_by_url("https://s/plain.mp4") is None

    @pytest.mark.asyncio(loop_scope="function")
    async def test_cleanup_task_skips_placed_rows_while_ledger_has_entries(
        self, repo: Repository, resource_store: ResourceStore, tmp_path: Path, idle_journal: ChangeJournal
    ) -> None:
        from amane.handlers import CleanupHandler, CleanupPayload

        await _place(resource_store, tmp_path)
        handler = CleanupHandler(repo, resource_store)
        payload = CleanupPayload(remove_missing_files=False)
        idle_journal.begin(JournalOp.MOVE, path=tmp_path / "a", dest=tmp_path / "b")
        assert (await handler.handle(payload)).success
        assert not await _offloaded(resource_store)  # 账本里还有可撤回记录: 本机文件是唯一一份, 不动

        idle_journal.clear()
        assert (await handler.handle(payload)).success
        assert await _offloaded(resource_store)
        assert await resource_store.get_by_url(URL) is not None


class TestOffloadExpectHash:
    @pytest.mark.asyncio
    async def test_changed_hash_is_not_deleted(self, resource_store: ResourceStore, tmp_path: Path) -> None:
        await _place(resource_store, tmp_path)
        record = await resource_store.get_by_url(URL)
        assert record is not None and record.content_hash
        stale = "0" * 64  # 核对之后整理 / 重下换了本机文件: 复核的哈希对不上
        assert await resource_store.offload_local(URL, "test", expect_hash=stale) == 0
        assert resource_store.full_path(record).exists()
        after = await resource_store.get_by_url(URL)
        assert after is not None
        assert (after.meta or {}).get("local", {}).get("state") != LOCAL_OFFLOADED
        assert await resource_store.offload_local(URL, "test", expect_hash=record.content_hash) > 0
        assert not resource_store.full_path(record).exists()

    @pytest.mark.asyncio
    async def test_cleared_placed_is_not_deleted(self, resource_store: ResourceStore, tmp_path: Path) -> None:
        assert await resource_store.acquire(URL, cast("WebClient", _Client())) is not None  # 没有落盘记录
        record = await resource_store.get_by_url(URL)
        assert record is not None and record.content_hash
        assert await resource_store.offload_local(URL, "test", expect_hash=record.content_hash) == 0
        assert resource_store.full_path(record).exists()

    @pytest.mark.asyncio
    async def test_sweep_passes_checked_hash(
        self, resource_store: ResourceStore, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """清理核对库里那份之后、拿锁之前本机文件被重下换掉: 新文件不删."""
        await _place(resource_store, tmp_path)
        original = resource_store.offload_local

        async def swapped(url: str, reason: str, *, expect_hash: str | None = None) -> int:
            record = await resource_store.get_by_url(url)
            assert record is not None
            resource_store.full_path(record).write_bytes(b"other")
            async with resource_store._write_session() as session:  # 模拟重下完成: 记录哈希换成新的
                row = await resource_store.get_by_url(url)
                assert row is not None
                row.content_hash = "f" * 64
                session.add(row)
                await session.commit()
            return await original(url, reason, expect_hash=expect_hash)

        monkeypatch.setattr(resource_store, "offload_local", swapped)
        result = await sweep_placed_trailers(
            resource_store, keep_days=0, video_threshold=0, count_videos=_counter(0), test_mode=False
        )
        assert result.offloaded == 0
        assert not await _offloaded(resource_store)


class TestBackgroundLifecycle:
    @pytest.mark.asyncio(loop_scope="function")
    async def test_startup_sweep_is_registered_and_exclusive(
        self, resource_store: ResourceStore, repo: Repository, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        reset_sweep_throttle()
        release = asyncio.Event()

        async def slow(*_a: object, **_k: object) -> None:
            await release.wait()

        monkeypatch.setattr(trailer_retention, "sweep_placed_trailers_for", slow)
        first = schedule_trailer_sweep(resource_store, repo, _due_hot, startup=True)
        assert first is not None and first in trailer_retention._background
        assert schedule_trailer_sweep(resource_store, repo, _due_hot) is None  # 启动那次没跑完, 整理触发的不并行
        release.set()
        await first
        # 启动那次不占节流额度
        second = schedule_trailer_sweep(resource_store, repo, _due_hot)
        assert second is not None
        await second
        reset_sweep_throttle()

    @pytest.mark.asyncio(loop_scope="function")
    async def test_cancel_background_sweeps_stops_running_tasks(
        self, resource_store: ResourceStore, repo: Repository, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        reset_sweep_throttle()

        async def forever(*_a: object, **_k: object) -> None:
            await asyncio.Event().wait()

        monkeypatch.setattr(trailer_retention, "sweep_placed_trailers_for", forever)
        task = schedule_trailer_sweep(resource_store, repo, _due_hot)
        assert task is not None
        await asyncio.sleep(0)
        await cancel_background_sweeps()
        assert task.cancelled()
        assert not trailer_retention._background
        reset_sweep_throttle()


class TestRedownloadKeepsMatchingUpscale:
    IMG = "https://s/cover.jpg"

    async def _upscaled_then_lost(self, store: ResourceStore) -> None:
        assert await store.acquire(self.IMG, cast("WebClient", _Client(b"orig"))) is not None
        record = await store.get_by_url(self.IMG)
        assert record is not None

        async def produce(_src: Path, out: Path) -> bool:
            out.write_bytes(b"upscaled-product")
            return True

        assert await store.upscale_in_place(record, {"scale": 2}, produce) is UpscaleOutcome.UPSCALED
        store.full_path(record).unlink()  # 本机原图丢了
        assert await store.resolve(self.IMG) is None

    @pytest.mark.asyncio
    async def test_same_hash_keeps_sr_and_product(self, resource_store: ResourceStore) -> None:
        await self._upscaled_then_lost(resource_store)
        assert await resource_store.acquire(self.IMG, cast("WebClient", _Client(b"orig"))) is not None
        row = await resource_store.get_by_url(self.IMG)
        assert row is not None
        assert "sr" in row.meta
        product = resource_store.sr_path(row)
        assert product is not None and product.read_bytes() == b"upscaled-product"

    @pytest.mark.asyncio
    async def test_different_hash_drops_sr(self, resource_store: ResourceStore) -> None:
        await self._upscaled_then_lost(resource_store)
        assert await resource_store.acquire(self.IMG, cast("WebClient", _Client(b"changed"))) is not None
        row = await resource_store.get_by_url(self.IMG)
        assert row is not None
        assert "sr" not in row.meta
        assert resource_store.sr_path(row) is None


class TestPurgeDecidesUnderLock:
    """R3-3: 出处 / 保护的判断与删除在同一把 URL 锁里; R3-4: 原因由调用方传; R3-5: 已清过的行不重复计数."""

    @staticmethod
    async def _purge_while_row_gets_placed(
        store: ResourceStore, tmp_path: Path, run: Callable[[], Coroutine[Any, Any, Any]]
    ) -> Any:
        """先占着该行的锁让清理排队, 在锁内给行加落盘记录, 再放行 (等于「判断之后、删除之前整理动了这行」)."""
        assert await store.acquire(URL, cast("WebClient", _Client())) is not None
        async with store._serialized(URL):
            task = asyncio.create_task(run())
            await asyncio.sleep(0.05)
            assert not task.done()
            async with store._write_session() as session:
                from sqlmodel import select

                from amane.db.models import Resource

                row = (await session.exec(select(Resource).where(Resource.url == URL))).one()
                row.meta = {
                    **(row.meta or {}),
                    "placed": [{"path": str(tmp_path / "lib.mp4"), "at": "2026-01-01T00:00:00+00:00"}],
                }
                session.add(row)
                await session.commit()
        return await task

    @pytest.mark.asyncio(loop_scope="function")
    async def test_purge_urls_placed_after_decision_keeps_record(
        self, resource_store: ResourceStore, tmp_path: Path
    ) -> None:
        result = await self._purge_while_row_gets_placed(
            resource_store, tmp_path, lambda: resource_store.purge_urls([URL], keep_provenance=True)
        )
        record = await resource_store.get_by_url(URL)
        assert record is not None and record.meta["placed"]  # 记录没被整行删
        assert record.meta["local"]["state"] == LOCAL_OFFLOADED  # 只删了本机文件
        assert result.removed == 1

    @pytest.mark.asyncio(loop_scope="function")
    async def test_purge_urls_protect_placed_rechecked_under_lock(
        self, resource_store: ResourceStore, tmp_path: Path
    ) -> None:
        result = await self._purge_while_row_gets_placed(
            resource_store,
            tmp_path,
            lambda: resource_store.purge_urls([URL], keep_provenance=True, protect_placed=True),
        )
        record = await resource_store.get_by_url(URL)
        assert record is not None and resource_store.full_path(record).exists()  # 保护: 本机文件也不动
        assert result.removed == 0

    @pytest.mark.asyncio(loop_scope="function")
    async def test_purge_unreferenced_placed_after_decision_keeps_record(
        self, resource_store: ResourceStore, tmp_path: Path
    ) -> None:
        count = await self._purge_while_row_gets_placed(
            resource_store, tmp_path, lambda: resource_store.purge_unreferenced(set(), set())
        )
        record = await resource_store.get_by_url(URL)
        assert record is not None and record.meta["placed"]
        assert record.meta["local"]["state"] == LOCAL_OFFLOADED
        assert count == 1

    @pytest.mark.asyncio
    async def test_reason_comes_from_caller(self, resource_store: ResourceStore, tmp_path: Path) -> None:
        await _place(resource_store, tmp_path)
        await resource_store.purge_urls([URL], keep_provenance=True, reason="data_page_clear:image_cache")
        record = await resource_store.get_by_url(URL)
        assert record is not None and record.meta["local"]["reason"] == "data_page_clear:image_cache"

    @pytest.mark.asyncio
    async def test_default_reason_is_unreferenced(self, resource_store: ResourceStore, tmp_path: Path) -> None:
        await _place(resource_store, tmp_path)
        await resource_store.purge_unreferenced(set(), set())
        record = await resource_store.get_by_url(URL)
        assert record is not None and record.meta["local"]["reason"] == "unreferenced"

    @pytest.mark.asyncio
    async def test_already_offloaded_row_not_counted_again(self, resource_store: ResourceStore, tmp_path: Path) -> None:
        await _place(resource_store, tmp_path)
        first = await resource_store.purge_urls([URL], keep_provenance=True)
        assert (first.removed, first.freed_bytes) == (1, len(b"video-bytes"))
        second = await resource_store.purge_urls([URL], keep_provenance=True)
        assert (second.removed, second.freed_bytes) == (0, 0)  # 本机文件早已不在, 不再算「已清除」
        assert await resource_store.get_by_url(URL) is not None


class TestShutdownOrdering:
    @pytest.mark.asyncio(loop_scope="function")
    async def test_schedule_refused_after_shutdown_begins(
        self, resource_store: ResourceStore, repo: Repository
    ) -> None:
        trailer_retention.begin_sweep_shutdown()
        assert schedule_trailer_sweep(resource_store, repo, _due_hot) is None
        assert schedule_trailer_sweep(resource_store, repo, _due_hot, startup=True) is None
        assert not trailer_retention._background
        reset_sweep_throttle()  # 复位标志 (start_app 也这样做)
        task = schedule_trailer_sweep(resource_store, repo, _due_hot)
        assert task is not None
        await task

    @pytest.mark.asyncio(loop_scope="function")
    async def test_aclose_cancels_sweeps_after_workers_and_before_engine_dispose(self) -> None:
        from unittest.mock import AsyncMock, MagicMock

        from amane.app.bootstrap import AppSession

        order: list[str] = []
        runtime = MagicMock()
        runtime.event_bus.close_all = AsyncMock()
        runtime.watcher_service = None
        runtime.playback_factory = None
        runtime.browser = None
        runtime.exit_health = None  # (fork)
        runtime.web_client.close = AsyncMock()
        runtime.translation_cache = None
        runtime.ruling_store = None
        runtime.raw_page_store = None
        runtime.sources_store = None
        runtime.lineage_store = None
        runtime.semantic = None
        runtime.embeddings = None
        stop_workers = AsyncMock(side_effect=lambda: order.append("stop_workers"))
        runtime.stop_workers = stop_workers
        engine = MagicMock()
        engine.dispose = AsyncMock(side_effect=lambda: order.append("dispose"))
        feed, cron = MagicMock(), MagicMock()
        feed.stop = AsyncMock()
        cron.stop = AsyncMock()
        idle = [asyncio.create_task(asyncio.sleep(0)) for _ in range(2)]
        session = AppSession(
            runtime=runtime,
            _engine=engine,
            _cron_scheduler=cron,
            _cron_task=idle[0],
            _feed_service=feed,
            _feed_task=idle[1],
        )

        async def fake_cancel() -> None:
            order.append("cancel_sweeps")

        import amane.app.bootstrap as bootstrap_mod

        original_cancel = bootstrap_mod.cancel_background_sweeps
        bootstrap_mod.cancel_background_sweeps = fake_cancel  # type: ignore[assignment]
        try:
            await session.aclose()
        finally:
            bootstrap_mod.cancel_background_sweeps = original_cancel
            reset_sweep_throttle()
        assert order == ["stop_workers", "cancel_sweeps", "dispose"]
