"""预告片本机缓存: 落盘后记位置, 到期 / 超门槛只删本机文件; 文件丢失保留记录, 重下更新原行."""

from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import TYPE_CHECKING, cast

import pytest

from amane.config.manager import HotSettings, ScrapingConfig
from amane.db.models import MediaFileStatus
from amane.media import ResourceStore
from amane.media.resource_store import LOCAL_MISSING, LOCAL_OFFLOADED, LOCAL_PRESENT
from amane.media.trailer_retention import sweep_placed_trailers, sweep_placed_trailers_for
from amane.net.http import WebClient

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
            await repo.create_media_file(library_id=1, path=f"/video/THR-{i}.mp4", number=f"THR-{i}")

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
        media = await repo.create_media_file(library_id=1, path="/video/SKP-1.mp4", number="SKP-1")
        assert media.id is not None
        await repo.update_media_file(media.id, status=MediaFileStatus.SKIP)
        hot = HotSettings(scraping=ScrapingConfig(trailer_keep_days=3, trailer_offload_video_threshold=0))
        await sweep_placed_trailers_for(resource_store, repo, hot, test_mode=False)
        assert not await self._offloaded(resource_store)
