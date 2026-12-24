"""重刮时资源跳过 / 重下判定: 本地完整性、远端核对 (HEAD)、视频 offloaded 已知、旧超分标记不碰."""

import io
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import cast

import pytest
from PIL import Image
from sqlmodel import select

from amane.db.models import Resource
from amane.media import ResourceStore
from amane.media.resource_store import (
    CHECK_DOWNLOADED,
    CHECK_SAME,
    CHECK_UNVERIFIABLE,
    LOCAL_MISSING,
)
from amane.net.http import RemoteInfo, WebClient

IMG = "https://s/a.jpg"
VID = "https://s/trailer.mp4"


def _png(color: str = "red") -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", (8, 8), color).save(buf, format="PNG")
    return buf.getvalue()


class _Client:
    """伪 WebClient: download 写固定内容并回报 RemoteInfo; head_info 回预设值 (None 表示失败).

    ``fail_status``: 非空时 download 失败并把这些状态码交给 ``status_out`` (``[]`` 即无状态码的失败, 如网络错);
    ``redirect_to``: 下载终址 (交给 ``reject_final_url`` 判占位图)."""

    def __init__(self, content: bytes, *, etag: str | None = "e1", last_modified: str | None = "lm1") -> None:
        self.content = content
        self.etag = etag
        self.last_modified = last_modified
        self.downloads: list[str] = []
        self.heads: list[str] = []
        self.head: RemoteInfo | None = RemoteInfo(len(content), etag, last_modified, None)
        self.head_error = False
        self.fail_status: list[int] | None = None
        self.redirect_to: str | None = None

    async def download(self, url: str, dest: Path, **kwargs: object) -> bool:
        self.downloads.append(url)
        reject = kwargs.get("reject_final_url")
        if self.redirect_to is not None and callable(reject) and reject(self.redirect_to):
            return False
        if self.fail_status is not None:
            status_out = kwargs.get("status_out")
            if isinstance(status_out, list):
                status_out.extend(self.fail_status)
            return False
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_bytes(self.content)
        info_out = kwargs.get("info_out")
        if isinstance(info_out, list):
            info_out.append(RemoteInfo(len(self.content), self.etag, self.last_modified, url + "?final"))
        return True

    async def head_info(self, url: str, **_kwargs: object) -> RemoteInfo | None:
        self.heads.append(url)
        if self.head_error:
            raise RuntimeError("boom")
        return self.head


def _wc(client: _Client) -> WebClient:
    return cast("WebClient", client)


async def _row(store: ResourceStore, url: str) -> Resource:
    row = await store.get_by_url(url)
    assert row is not None
    return row


async def _age_check(store: ResourceStore, url: str, hours: float) -> None:
    old = (datetime.now(UTC) - timedelta(hours=hours)).isoformat()
    row = await _row(store, url)
    remote = dict((row.meta or {}).get("remote") or {})
    remote["checked_at"] = old
    assert await store.patch_meta(url, set_={"remote": remote})


class TestRemoteMeta:
    @pytest.mark.asyncio
    async def test_download_records_remote(self, resource_store: ResourceStore) -> None:
        client = _Client(_png())
        assert await resource_store.acquire(IMG, _wc(client)) is not None
        remote = (await _row(resource_store, IMG)).meta["remote"]
        assert remote["length"] == len(_png())
        assert remote["etag"] == "e1"
        assert remote["last_modified"] == "lm1"
        assert remote["final_url"] == IMG + "?final"
        assert remote["check"] == CHECK_DOWNLOADED
        assert remote["checked_at"]


class TestLocalIntegrity:
    @pytest.mark.asyncio
    async def test_size_mismatch_redownloads_with_reason(self, resource_store: ResourceStore) -> None:
        client = _Client(_png())
        path = await resource_store.acquire(IMG, _wc(client))
        assert path is not None
        path.write_bytes(path.read_bytes()[:-5])  # 截断
        again = await resource_store.acquire(IMG, _wc(client))
        assert again is not None
        assert len(client.downloads) == 2
        assert again.read_bytes() == _png()
        row = await _row(resource_store, IMG)
        entry = row.meta["history"][-1]
        assert entry["reason"] == "local_size_mismatch"
        assert entry["size"] == len(_png())
        assert entry["remote"]["check"] == CHECK_DOWNLOADED  # 旧 remote 跟着进 history

    @pytest.mark.asyncio
    async def test_intact_file_is_not_downloaded_again(self, resource_store: ResourceStore) -> None:
        client = _Client(_png())
        await resource_store.acquire(IMG, _wc(client))
        await resource_store.acquire(IMG, _wc(client))
        assert len(client.downloads) == 1

    @pytest.mark.asyncio
    async def test_missing_file_redownload_has_reason(self, resource_store: ResourceStore) -> None:
        client = _Client(_png())
        path = await resource_store.acquire(IMG, _wc(client))
        assert path is not None
        path.unlink()
        assert await resource_store.acquire(IMG, _wc(client)) is not None
        assert (await _row(resource_store, IMG)).meta["history"][-1]["reason"] == "local_missing"

    @pytest.mark.asyncio
    async def test_legacy_marker_row_untouched(self, resource_store: ResourceStore) -> None:
        """带旧就地超分标记 (有 sr、无 file) 的行: 盘上大小对不上、HEAD 也不同, 都不重下."""
        client = _Client(_png())
        path = await resource_store.acquire(IMG, _wc(client))
        assert path is not None
        assert await resource_store.patch_meta(IMG, set_={"sr": {"scale": 2}})
        path.write_bytes(b"upscaled-in-place-bytes")
        client.head = RemoteInfo(999999, "other", "other", None)
        assert await resource_store.acquire(IMG, _wc(client), recheck_hours=0) == path
        assert client.downloads == [IMG]
        assert client.heads == []
        assert path.read_bytes() == b"upscaled-in-place-bytes"

    @pytest.mark.asyncio
    async def test_sr_legacy_survives_redownload(self, resource_store: ResourceStore) -> None:
        client = _Client(_png())
        path = await resource_store.acquire(IMG, _wc(client))
        assert path is not None
        assert await resource_store.patch_meta(IMG, set_={"sr_legacy": {"file": "x"}})
        path.write_bytes(b"short")
        assert await resource_store.acquire(IMG, _wc(client)) is not None
        meta = (await _row(resource_store, IMG)).meta
        assert meta["sr_legacy"] == {"file": "x"}
        assert meta["history"][-1]["reason"] == "local_size_mismatch"


class TestVideo:
    @pytest.mark.asyncio
    async def test_offloaded_is_known_not_downloaded(self, resource_store: ResourceStore) -> None:
        client = _Client(b"video-bytes")
        assert await resource_store.acquire(VID, _wc(client), kind="video") is not None
        row = await _row(resource_store, VID)
        async with resource_store._write_session() as session:  # 与到期清理同一路径
            assert await resource_store._offload_locked(session, row, "age") is not None
        assert await resource_store.known_offloaded(VID, kind="video")
        assert not await resource_store.known_offloaded(VID + "x", kind="video")  # 没有记录

    @pytest.mark.asyncio
    async def test_missing_is_not_known_offloaded_and_downloads(self, resource_store: ResourceStore) -> None:
        client = _Client(b"video-bytes")
        path = await resource_store.acquire(VID, _wc(client), kind="video")
        assert path is not None
        path.unlink()
        assert await resource_store.resolve(VID) is None  # 记 missing
        assert (await _row(resource_store, VID)).meta["local"]["state"] == LOCAL_MISSING
        assert not await resource_store.known_offloaded(VID, kind="video")
        assert await resource_store.acquire(VID, _wc(client), kind="video") is not None
        assert len(client.downloads) == 2

    @pytest.mark.asyncio
    async def test_no_record_downloads(self, resource_store: ResourceStore) -> None:
        client = _Client(b"video-bytes")
        assert not await resource_store.known_offloaded(VID, kind="video")
        assert await resource_store.acquire(VID, _wc(client), kind="video") is not None
        assert client.downloads == [VID]

    @pytest.mark.asyncio
    async def test_offloaded_redownload_when_asked_and_reason(self, resource_store: ResourceStore) -> None:
        """整理要放预告片时直接 acquire: 照常重下, history 写 local_offloaded."""
        client = _Client(b"video-bytes")
        await resource_store.acquire(VID, _wc(client), kind="video")
        row = await _row(resource_store, VID)
        async with resource_store._write_session() as session:
            await resource_store._offload_locked(session, row, "age")
        assert await resource_store.acquire(VID, _wc(client)) is not None
        assert (await _row(resource_store, VID)).meta["history"][-1]["reason"] == "local_offloaded"

    @pytest.mark.asyncio
    async def test_video_never_sends_head(self, resource_store: ResourceStore) -> None:
        client = _Client(b"video-bytes")
        await resource_store.acquire(VID, _wc(client), kind="video", recheck_hours=0)
        await resource_store.acquire(VID, _wc(client), kind="video", recheck_hours=0)
        assert client.heads == []
        assert len(client.downloads) == 1


class TestHeadRecheck:
    @pytest.mark.asyncio
    async def test_same_skips_and_updates_checked_at(self, resource_store: ResourceStore) -> None:
        client = _Client(_png())
        await resource_store.acquire(IMG, _wc(client))
        await _age_check(resource_store, IMG, 48)
        before = (await _row(resource_store, IMG)).meta["remote"]["checked_at"]
        assert await resource_store.acquire(IMG, _wc(client), recheck_hours=24) is not None
        assert client.heads == [IMG]
        assert len(client.downloads) == 1
        remote = (await _row(resource_store, IMG)).meta["remote"]
        assert remote["check"] == CHECK_SAME
        assert remote["checked_at"] > before

    @pytest.mark.asyncio
    @pytest.mark.parametrize("field", ["length", "etag", "last_modified"])
    async def test_any_difference_redownloads_with_detail(self, resource_store: ResourceStore, field: str) -> None:
        client = _Client(_png())
        await resource_store.acquire(IMG, _wc(client))
        await _age_check(resource_store, IMG, 48)
        n = len(_png())
        client.head = RemoteInfo(
            n + 1 if field == "length" else n,
            "e2" if field == "etag" else "e1",
            "lm2" if field == "last_modified" else "lm1",
            None,
        )
        client.content = _png("blue")
        assert await resource_store.acquire(IMG, _wc(client), recheck_hours=24) is not None
        assert len(client.downloads) == 2
        entry = (await _row(resource_store, IMG)).meta["history"][-1]
        assert entry["reason"] == "remote_changed"
        assert field in entry["detail"]

    @pytest.mark.asyncio
    async def test_head_failure_keeps_file_unverifiable(self, resource_store: ResourceStore) -> None:
        client = _Client(_png())
        path = await resource_store.acquire(IMG, _wc(client))
        await _age_check(resource_store, IMG, 48)
        client.head = None
        assert await resource_store.acquire(IMG, _wc(client), recheck_hours=24) == path
        assert len(client.downloads) == 1
        remote = (await _row(resource_store, IMG)).meta["remote"]
        assert remote["check"] == CHECK_UNVERIFIABLE
        assert remote["length"] == len(_png())  # 旧所知不丢
        # 节流: 刚核对过, 不再发 HEAD
        await resource_store.acquire(IMG, _wc(client), recheck_hours=24)
        assert len(client.heads) == 1

    @pytest.mark.asyncio
    async def test_head_exception_is_unverifiable(self, resource_store: ResourceStore) -> None:
        client = _Client(_png())
        path = await resource_store.acquire(IMG, _wc(client))
        await _age_check(resource_store, IMG, 48)
        client.head_error = True
        assert await resource_store.acquire(IMG, _wc(client), recheck_hours=24) == path
        assert (await _row(resource_store, IMG)).meta["remote"]["check"] == CHECK_UNVERIFIABLE

    @pytest.mark.asyncio
    async def test_old_row_without_remote_compares_row_size(self, resource_store: ResourceStore) -> None:
        client = _Client(_png())
        await resource_store.acquire(IMG, _wc(client))
        async with resource_store._write_session() as session:
            row = (await session.exec(select(Resource).where(Resource.url == IMG))).one()
            meta = dict(row.meta)
            del meta["remote"]
            row.meta = meta
            session.add(row)
            await session.commit()
        client.head = RemoteInfo(len(_png()), None, None, None)
        await resource_store.acquire(IMG, _wc(client), recheck_hours=24)
        assert client.heads == [IMG]
        assert len(client.downloads) == 1  # 与 row.size 一致: 跳过
        assert (await _row(resource_store, IMG)).meta["remote"]["check"] == CHECK_SAME
        # 旧行长度不同: 重下
        async with resource_store._write_session() as session:
            row = (await session.exec(select(Resource).where(Resource.url == IMG))).one()
            meta = dict(row.meta)
            del meta["remote"]
            row.meta = meta
            session.add(row)
            await session.commit()
        client.head = RemoteInfo(len(_png()) * 10, None, None, None)
        await resource_store.acquire(IMG, _wc(client), recheck_hours=24)
        assert len(client.downloads) == 2
        assert (await _row(resource_store, IMG)).meta["history"][-1]["detail"]["length"]["now"] == len(_png()) * 10


class TestRecheckHours:
    @pytest.mark.asyncio
    async def test_throttle_by_hours(self, resource_store: ResourceStore) -> None:
        client = _Client(_png())
        await resource_store.acquire(IMG, _wc(client))
        await resource_store.acquire(IMG, _wc(client), recheck_hours=24)  # 刚下载: 不到期
        assert client.heads == []
        await _age_check(resource_store, IMG, 25)
        await resource_store.acquire(IMG, _wc(client), recheck_hours=24)
        assert len(client.heads) == 1

    @pytest.mark.asyncio
    async def test_zero_checks_every_time(self, resource_store: ResourceStore) -> None:
        client = _Client(_png())
        await resource_store.acquire(IMG, _wc(client))
        await resource_store.acquire(IMG, _wc(client), recheck_hours=0)
        await resource_store.acquire(IMG, _wc(client), recheck_hours=0)
        assert len(client.heads) == 2

    @pytest.mark.asyncio
    async def test_none_never_checks(self, resource_store: ResourceStore) -> None:
        client = _Client(_png())
        await resource_store.acquire(IMG, _wc(client))
        await _age_check(resource_store, IMG, 999)
        await resource_store.acquire(IMG, _wc(client))
        assert client.heads == []


class TestReviewFixes:
    """Opus 审核第 1 轮 (M1 M2 S1~S7 N1~N6) 的回归用例."""

    @pytest.mark.asyncio
    async def test_changed_but_download_fails_is_throttled(self, resource_store: ResourceStore) -> None:
        """M1(b): 远端「变了」而重下失败: 保留旧文件, 写 checked_at / changed_unfetched / pending, 24 小时内不再 HEAD + GET."""
        client = _Client(_png())
        path = await resource_store.acquire(IMG, _wc(client))
        await _age_check(resource_store, IMG, 48)
        client.head = RemoteInfo(len(_png()) + 9, "e1", "lm1", None)
        client.fail_status = []
        assert await resource_store.acquire(IMG, _wc(client), recheck_hours=24) == path
        remote = (await _row(resource_store, IMG)).meta["remote"]
        assert remote["check"] == "changed_unfetched"
        assert remote["pending"]["length"]["now"] == len(_png()) + 9
        for _ in range(2):
            assert await resource_store.acquire(IMG, _wc(client), recheck_hours=24) == path
        assert len(client.heads) == 1
        assert len(client.downloads) == 2  # 首次 + 那一次失败的重下

    @pytest.mark.asyncio
    async def test_changed_but_not_an_image_is_throttled(self, resource_store: ResourceStore) -> None:
        client = _Client(_png())
        path = await resource_store.acquire(IMG, _wc(client), image_only=True)
        await _age_check(resource_store, IMG, 48)
        client.head = RemoteInfo(len(_png()) + 9, "e1", "lm1", None)
        client.content = b"<html>not an image</html>"
        assert await resource_store.acquire(IMG, _wc(client), recheck_hours=24, image_only=True) == path
        assert path is not None
        assert path.read_bytes() == _png()
        assert (await _row(resource_store, IMG)).meta["remote"]["check"] == "changed_unfetched"
        await resource_store.acquire(IMG, _wc(client), recheck_hours=24, image_only=True)
        assert len(client.heads) == 1

    @pytest.mark.asyncio
    async def test_remote_changed_failure_returns_old_file_but_size_mismatch_failure_returns_none(
        self, resource_store: ResourceStore
    ) -> None:
        client = _Client(_png())
        path = await resource_store.acquire(IMG, _wc(client))
        assert path is not None
        await _age_check(resource_store, IMG, 48)
        client.head = RemoteInfo(len(_png()) + 9, "e1", "lm1", None)
        client.fail_status = [500]
        assert await resource_store.acquire(IMG, _wc(client), recheck_hours=24) == path
        path.write_bytes(b"cut")  # 本地损坏, 重下又失败: 不能把损坏的文件当命中
        assert await resource_store.acquire(IMG, _wc(client)) is None

    @pytest.mark.asyncio
    async def test_weak_etag_and_last_modified_instants_compare_equal(self, resource_store: ResourceStore) -> None:
        """S1: ``W/"x"`` 与 ``"x"`` 相同; 同一时刻的不同写法相同."""
        client = _Client(_png(), etag='"x"', last_modified="Wed, 21 Oct 2015 07:28:00 GMT")
        path = await resource_store.acquire(IMG, _wc(client))
        await _age_check(resource_store, IMG, 48)
        client.head = RemoteInfo(len(_png()), 'W/"x"', "Wed, 21 Oct 2015 07:28:00 +0000", None)
        assert await resource_store.acquire(IMG, _wc(client), recheck_hours=24) == path
        assert len(client.downloads) == 1
        assert (await _row(resource_store, IMG)).meta["remote"]["check"] == CHECK_SAME
        await _age_check(resource_store, IMG, 48)
        client.head = RemoteInfo(len(_png()), '"x"', "Wed, 21 Oct 2015 07:29:00 GMT", None)  # 真的不同
        await resource_store.acquire(IMG, _wc(client), recheck_hours=24)
        assert len(client.downloads) == 2

    @pytest.mark.asyncio
    async def test_unchanged_content_after_remote_changed_merges_head_values(
        self, resource_store: ResourceStore
    ) -> None:
        """S2: HEAD 说变了而重下的哈希没变: history 记 content_unchanged, HEAD 的值并进 remote, 下个周期不再重下."""
        client = _Client(_png())
        await resource_store.acquire(IMG, _wc(client))
        await _age_check(resource_store, IMG, 48)
        client.head = RemoteInfo(len(_png()) + 100, "e1", "lm1", None)  # HEAD 的长度与 GET 对不上 (同一份内容)
        await resource_store.acquire(IMG, _wc(client), recheck_hours=24)
        row = await _row(resource_store, IMG)
        assert row.meta["history"][-1]["content_unchanged"] is True
        assert row.meta["remote"]["length"] == len(_png()) + 100
        await _age_check(resource_store, IMG, 48)
        await resource_store.acquire(IMG, _wc(client), recheck_hours=24)
        assert len(client.downloads) == 2  # 没有第三次
        assert (await _row(resource_store, IMG)).meta["remote"]["check"] == CHECK_SAME

    @pytest.mark.asyncio
    async def test_probe_exception_is_logged_with_traceback(self, resource_store: ResourceStore) -> None:
        """S3: 核对抛的任何异常按「无法核对」处理, 但留下带堆栈的警告 (不静默吞掉)."""
        import structlog.testing

        client = _Client(_png())
        await resource_store.acquire(IMG, _wc(client))
        await _age_check(resource_store, IMG, 48)
        client.head_error = True
        with structlog.testing.capture_logs() as logs:
            await resource_store.acquire(IMG, _wc(client), recheck_hours=24)
        probe = [e for e in logs if e["event"] == "resource head probe error"]
        assert probe
        assert probe[0]["log_level"] == "warning"
        assert probe[0]["exc_info"] is True

    @pytest.mark.asyncio
    async def test_redownload_goes_through_replace_with_retry(
        self, resource_store: ResourceStore, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """S4: 改名到已存在的目标走 ``_replace_with_retry`` (Windows 上有人在读会 PermissionError)."""
        from amane.media import resource_store as rs_mod

        calls: list[Path] = []
        real = rs_mod._replace_with_retry

        async def spy(src: Path, dst: Path) -> None:
            calls.append(dst)
            await real(src, dst)

        monkeypatch.setattr(rs_mod, "_replace_with_retry", spy)
        client = _Client(_png())
        path = await resource_store.acquire(IMG, _wc(client))
        assert path is not None
        path.write_bytes(b"cut")
        await resource_store.acquire(IMG, _wc(client))
        assert calls == [path, path]

    @pytest.mark.asyncio
    async def test_remote_changed_marks_cropped_dependents_stale_and_they_are_remade(
        self, resource_store: ResourceStore
    ) -> None:
        """S6: 封面重下 (内容变了) 后, 以它为源的裁切海报标待重裁, 下次 ``acquire_derived`` 重做而不是返回旧成品."""
        client = _Client(_png())
        await resource_store.acquire(IMG, _wc(client))
        made: list[str] = []

        def producer(color: str):
            async def run(dest: Path) -> bool:
                made.append(color)
                dest.write_bytes(_png(color))
                return True

            return run

        first = await resource_store.acquire_derived(IMG, "crop", "0.7", producer("red"))
        assert first is not None
        assert (await resource_store.acquire_derived(IMG, "crop", "0.7", producer("red"))) is not None
        assert made == ["red"]  # 命中
        await _age_check(resource_store, IMG, 48)
        client.head = RemoteInfo(len(_png("blue")) + 1, "e2", "lm1", None)
        client.content = _png("blue")
        await resource_store.acquire(IMG, _wc(client), recheck_hours=24)
        assert (await _row(resource_store, first.url)).meta.get("sr_recrop") is True
        again = await resource_store.acquire_derived(IMG, "crop", "0.7", producer("blue"))
        assert again is not None
        assert made == ["red", "blue"]
        assert "sr_recrop" not in (await _row(resource_store, first.url)).meta

    @pytest.mark.asyncio
    async def test_unchanged_content_does_not_mark_dependents(self, resource_store: ResourceStore) -> None:
        client = _Client(_png())
        await resource_store.acquire(IMG, _wc(client))

        async def run(dest: Path) -> bool:
            dest.write_bytes(_png("red"))
            return True

        derived = await resource_store.acquire_derived(IMG, "crop", "0.7", run)
        assert derived is not None
        await _age_check(resource_store, IMG, 48)
        client.head = RemoteInfo(len(_png()) + 100, "e1", "lm1", None)
        await resource_store.acquire(IMG, _wc(client), recheck_hours=24)
        assert "sr_recrop" not in (await _row(resource_store, derived.url)).meta

    @pytest.mark.asyncio
    async def test_head_success_without_comparable_headers_is_unverifiable(self, resource_store: ResourceStore) -> None:
        client = _Client(_png(), etag=None, last_modified=None)
        path = await resource_store.acquire(IMG, _wc(client))
        await _age_check(resource_store, IMG, 48)
        client.head = RemoteInfo(None, None, None, None, 200)
        assert await resource_store.acquire(IMG, _wc(client), recheck_hours=24) == path
        assert (await _row(resource_store, IMG)).meta["remote"]["check"] == CHECK_UNVERIFIABLE

    @pytest.mark.asyncio
    async def test_legacy_marker_row_meta_is_byte_for_byte_unchanged(self, resource_store: ResourceStore) -> None:
        client = _Client(_png())
        path = await resource_store.acquire(IMG, _wc(client))
        assert path is not None
        assert await resource_store.patch_meta(IMG, set_={"sr": {"scale": 2}})
        path.write_bytes(b"upscaled")
        before = (await _row(resource_store, IMG)).meta
        client.head = RemoteInfo(999, "z", "z", None)
        await resource_store.acquire(IMG, _wc(client), recheck_hours=0)
        assert (await _row(resource_store, IMG)).meta == before

    @pytest.mark.asyncio
    async def test_size_none_does_not_count_as_mismatch(self, resource_store: ResourceStore) -> None:
        """N1: 记录没有 size 时不判损坏."""
        client = _Client(_png())
        await resource_store.acquire(IMG, _wc(client))
        async with resource_store._write_session() as session:
            row = (await session.exec(select(Resource).where(Resource.url == IMG))).one()
            row.size = None
            session.add(row)
            await session.commit()
        await resource_store.acquire(IMG, _wc(client))
        assert len(client.downloads) == 1

    @pytest.mark.asyncio
    async def test_placed_kept_when_redownload_content_equals_placed_copy(self, resource_store: ResourceStore) -> None:
        """N5: 预告片本地损坏重下, 内容与落盘那份相同: ``placed`` 保留, 之后仍按到期清理处理."""
        client = _Client(b"video-bytes")
        path = await resource_store.acquire(VID, _wc(client), kind="video")
        assert path is not None
        assert await resource_store.mark_placed(VID, "/lib/a-trailer.mp4")
        path.write_bytes(b"cut")
        assert await resource_store.acquire(VID, _wc(client), kind="video") is not None
        row = await _row(resource_store, VID)
        assert row.meta["placed"][0]["path"].endswith("a-trailer.mp4")
        assert row.meta["history"][-1]["placed"]
        # 内容不同则不保留 (库里那份不是现在这份)
        path.write_bytes(b"cut")
        client.content = b"other-video-bytes"
        await resource_store.acquire(VID, _wc(client), kind="video")
        assert "placed" not in (await _row(resource_store, VID)).meta

    @pytest.mark.asyncio
    async def test_known_offloaded_false_when_file_still_exists(self, resource_store: ResourceStore) -> None:
        client = _Client(b"video-bytes")
        await resource_store.acquire(VID, _wc(client), kind="video")
        assert await resource_store.patch_meta(VID, set_={"local": {"state": "offloaded", "at": "x"}})
        assert not await resource_store.known_offloaded(VID, kind="video")  # 状态说清了但盘上还在

    @pytest.mark.asyncio
    async def test_image_with_offloaded_state_redownloads_normally(self, resource_store: ResourceStore) -> None:
        client = _Client(_png())
        path = await resource_store.acquire(IMG, _wc(client))
        assert path is not None
        row = await _row(resource_store, IMG)
        async with resource_store._write_session() as session:
            await resource_store._offload_locked(session, row, "age")
        assert not await resource_store.known_offloaded(IMG)  # 图片不当「已知本机无文件」
        assert await resource_store.acquire(IMG, _wc(client)) is not None
        assert len(client.downloads) == 2


class TestUpstreamPlaceholderMemory:
    @pytest.mark.asyncio
    async def test_placeholder_download_is_remembered(self, resource_store: ResourceStore) -> None:
        """Q201: 下载终址是占位图时记下这个网址, 界面代理据此直接回「没有图」; 正常下载的不记."""
        url = "https://pics.dmm.co.jp/digital/video/x/x-1.jpg"
        client = _Client(_png())
        client.redirect_to = "https://pics.dmm.com/mono/movie/n/now_printing/now_printing.jpg"
        assert await resource_store.acquire(url, _wc(client)) is None
        assert resource_store.is_upstream_placeholder(url)

        ok = "https://pics.dmm.co.jp/digital/video/x/x-2.jpg"
        assert await resource_store.acquire(ok, _wc(_Client(_png("blue")))) is not None
        assert not resource_store.is_upstream_placeholder(ok)

    @pytest.mark.asyncio
    async def test_placeholder_not_downloaded_again_within_window(self, resource_store: ResourceStore) -> None:
        """Q205: 首次就拿到占位图 (没有资源行) 时, 24 小时内同一网址不再发下载请求."""
        url = "https://pics.dmm.co.jp/digital/video/x/x-5.jpg"
        client = _Client(_png())
        client.redirect_to = "https://pics.dmm.com/mono/movie/n/now_printing/now_printing.jpg"
        for _ in range(5):
            assert await resource_store.acquire(url, _wc(client)) is None
        assert len(client.downloads) == 1

    @pytest.mark.asyncio
    async def test_memory_hit_still_reports_source_gone(self, resource_store: ResourceStore) -> None:
        """内存占位表命中也按「已下架」报给剧照兜底 (all_gone 仍为真), 不当瞬时失败."""
        from amane.media.stills_round import ExtrafanartReport

        url = "https://pics.dmm.co.jp/digital/video/x/x-6.jpg"
        client = _Client(_png())
        client.redirect_to = "https://pics.dmm.com/mono/movie/n/now_printing/now_printing.jpg"
        assert await resource_store.acquire(url, _wc(client)) is None
        verdicts: list[str] = []
        assert await resource_store.acquire(url, _wc(client), verdict_out=verdicts) is None
        assert len(client.downloads) == 1
        report = ExtrafanartReport()
        report.note(url, None, verdicts)
        assert report.all_gone

    @pytest.mark.asyncio
    async def test_short_recheck_window_narrows_or_disables_the_memory(self, resource_store: ResourceStore) -> None:
        """重刮给的核对间隔更短 (或 0) 时, 内存占位表的窗口随之缩短 / 不拦."""
        url = "https://pics.dmm.co.jp/digital/video/x/x-7.jpg"
        client = _Client(_png())
        client.redirect_to = "https://pics.dmm.com/mono/movie/n/now_printing/now_printing.jpg"
        assert await resource_store.acquire(url, _wc(client)) is None
        assert resource_store.is_upstream_placeholder(url, recheck_hours=1)
        assert not resource_store.is_upstream_placeholder(url, recheck_hours=0)
        await resource_store.acquire(url, _wc(client), recheck_hours=0)
        assert len(client.downloads) == 2

    @pytest.mark.asyncio
    async def test_placeholder_memory_cleared_by_later_success(
        self, resource_store: ResourceStore, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """过期后重下成功, 记下的占位作废 (DMM 的 NOW PRINTING 是临时的)."""
        from amane.media import resource_store as module

        url = "https://pics.dmm.co.jp/digital/video/x/x-3.jpg"
        client = _Client(_png())
        client.redirect_to = "https://pics.dmm.com/mono/movie/n/now_printing/now_printing.jpg"
        assert await resource_store.acquire(url, _wc(client)) is None
        assert resource_store.is_upstream_placeholder(url)
        real = module.time.time
        monkeypatch.setattr(
            module.time, "time", lambda: real() + module.RETRY_DAYS * 86400 + 1
        )  # (fork) 拒收结论沿用 30 天
        assert await resource_store.acquire(url, _wc(_Client(_png("blue")))) is not None
        assert not resource_store.is_upstream_placeholder(url)

    @pytest.mark.asyncio
    async def test_placeholder_memory_survives_restart(
        self, resource_store: ResourceStore, resource_engine, tmp_path
    ) -> None:
        """Q201 复发: 重启 (新 ResourceStore, 同数据目录) 后 24 小时内仍不再去上游取同一占位网址."""
        url = "https://pics.dmm.co.jp/digital/video/x/x-8.jpg"
        client = _Client(_png())
        client.redirect_to = "https://pics.dmm.com/mono/movie/n/now_printing/now_printing.jpg"
        assert await resource_store.acquire(url, _wc(client)) is None
        assert len(client.downloads) == 1
        resource_store.flush_placeholder_memory()  # 关闭时的落盘 (平时去抖几秒合并写)

        restarted = ResourceStore(engine=resource_engine, base_dir=tmp_path / "resources")
        assert restarted.is_upstream_placeholder(url)
        assert await restarted.acquire(url, _wc(client)) is None
        assert len(client.downloads) == 1

    @pytest.mark.asyncio
    async def test_placeholder_memory_writes_are_coalesced(self, resource_store: ResourceStore, tmp_path) -> None:
        """占位记录变动打脏标记, 去抖期内的多次变动只写一次盘; 关闭时 flush 立刻写出."""
        from amane.media import resource_store as module

        path = tmp_path / module._PLACEHOLDER_MEMORY_FILE
        path.unlink(missing_ok=True)
        saves: list[int] = []
        original = resource_store._save_placeholder_memory
        resource_store._save_placeholder_memory = lambda: (saves.append(1), original())[1]  # type: ignore[method-assign]
        for n in range(5):
            resource_store._note_upstream_placeholder(f"https://h/{n}.jpg")
        assert saves == [] and not path.exists()  # 还没写
        resource_store.flush_placeholder_memory()
        assert saves == [1] and path.exists()
        resource_store.flush_placeholder_memory()
        assert saves == [1]  # 没有新变动不重写

    def test_placeholder_memory_file_drops_expired_and_garbage(
        self, resource_store: ResourceStore, resource_engine, tmp_path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """落盘的占位记录: 过期的不读回, 文件损坏当空表."""
        import time as _time

        from amane.media import resource_store as module

        path = tmp_path / module._PLACEHOLDER_MEMORY_FILE
        old, new = "https://h/old.jpg", "https://h/new.jpg"
        path.write_text(
            f'{{"{old}": {_time.time() - module.PLACEHOLDER_RETRY_HOURS * 3600 - 5}, "{new}": {_time.time()}}}',
            encoding="utf-8",
        )
        store = ResourceStore(engine=resource_engine, base_dir=tmp_path / "resources")
        assert store.is_upstream_placeholder(new)
        assert not store.is_upstream_placeholder(old)
        path.write_text("{not json", encoding="utf-8")
        assert not ResourceStore(engine=resource_engine, base_dir=tmp_path / "resources").is_upstream_placeholder(new)

    def test_placeholder_memory_expires(self, resource_store: ResourceStore, monkeypatch: pytest.MonkeyPatch) -> None:
        """记下的占位过了 ``PLACEHOLDER_RETRY_HOURS`` 作废, 进程不重启也会再去取."""
        from amane.media import resource_store as module

        now = [1000.0]
        monkeypatch.setattr(module.time, "time", lambda: now[0])
        url = "https://pics.dmm.co.jp/digital/video/x/x-4.jpg"
        resource_store._note_upstream_placeholder(url)
        now[0] += module.PLACEHOLDER_RETRY_HOURS * 3600 - 1
        assert resource_store.is_upstream_placeholder(url)
        now[0] += 2
        assert not resource_store.is_upstream_placeholder(url)
        assert url not in resource_store._upstream_placeholders


class TestPathlessUrl:
    @pytest.mark.asyncio
    @pytest.mark.parametrize("url", ["https://c0.jdbstatic.com/", "https://c0.jdbstatic.com", "http://x.example/"])
    async def test_pathless_url_is_not_requested(self, resource_store: ResourceStore, url: str) -> None:
        """Q206: 没有路径的网址 (图床根地址 / 空 src) 不发请求, 不写记录."""
        client = _Client(_png())
        assert await resource_store.acquire(url, _wc(client)) is None
        assert client.downloads == []
        assert await resource_store.get_by_url(url) is None


@pytest.mark.asyncio
async def test_cache_rescrape_materialize_sends_no_request_for_cached_images(
    resource_store: ResourceStore, tmp_path: Path
) -> None:
    """Q235: 用缓存重刮 (revalidate_remote=False) 时, 本地已有同网址的图片零请求 (下载与 HEAD 都没有); 强制刷新才核对; 网址变了才下载新的."""
    from amane.config import HotSettings, ScrapingConfig
    from amane.enums import DownloadableResource
    from amane.media import materialize_images
    from amane.parsing import ContentType

    cfg = HotSettings(
        scraping=ScrapingConfig(
            download_resources=[DownloadableResource.thumb], resource_recheck_hours=0, verify_cover=False
        )
    )
    client = _Client(_png())

    async def run(url: str, *, revalidate: bool) -> None:
        await materialize_images(
            [],
            [url],
            [],
            resource_store,
            _wc(client),
            cfg,
            tmp_path,
            content_type=ContentType.CENSORED,
            revalidate_remote=revalidate,
        )

    await run("https://s/t1.jpg", revalidate=True)  # 首次: 下载
    assert client.downloads == ["https://s/t1.jpg"] and client.heads == []
    await run("https://s/t1.jpg", revalidate=False)  # 用缓存重刮: 一个请求都没有
    assert client.downloads == ["https://s/t1.jpg"] and client.heads == []
    await run("https://s/t1.jpg", revalidate=True)  # 强制刷新 (核对间隔 0): 才发 HEAD, 没变不重下
    assert client.heads == ["https://s/t1.jpg"] and client.downloads == ["https://s/t1.jpg"]
    await run("https://s/t2.jpg", revalidate=False)  # 网址变了: 下载新网址
    assert client.downloads == ["https://s/t1.jpg", "https://s/t2.jpg"]


@pytest.mark.asyncio
async def test_empty_or_missing_local_file_is_downloaded_again(resource_store: ResourceStore) -> None:
    """Q235: 文件缺失或大小为 0 (损坏) 才重下, 即使不核对远端."""
    client = _Client(_png())
    path = await resource_store.acquire(IMG, _wc(client))
    assert path is not None and len(client.downloads) == 1
    path.write_bytes(b"")
    row = await _row(resource_store, IMG)
    assert row.size not in (None, 0)
    again = await resource_store.acquire(IMG, _wc(client), recheck_hours=None)
    assert again is not None and len(client.downloads) == 2 and again.stat().st_size > 0
    again.unlink()
    third = await resource_store.acquire(IMG, _wc(client), recheck_hours=None)
    assert third is not None and len(client.downloads) == 3
