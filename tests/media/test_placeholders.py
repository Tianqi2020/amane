"""占位图 / 下架: 占位图表、判定路径 (哈希主判据、终址标记、HEAD 已下架)、已存占位行、预告片、按大小兜底与待审清单."""

import hashlib
import io
from pathlib import Path

import pytest
from PIL import Image

from amane.media import ResourceStore
from amane.media import placeholders as ph
from amane.media.placeholder_scan import RowInfo, Usage, evaluate_rows
from amane.media.placeholders import (
    HostRule,
    PlaceholderLedger,
    SizePolicy,
    is_placeholder_url,
    is_source_gone,
    placeholder_sizes,
)
from amane.net.http import RemoteInfo
from tests.media.test_resource_recheck import IMG, VID, _age_check, _Client, _png, _row, _wc

pytestmark = pytest.mark.placeholder_size

DMM_IMG = "https://pics.dmm.co.jp/mono/movie/adult/abc123/abc123pl.jpg"


def _sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _img(size: int, color: str = "red") -> bytes:
    """合法 PNG 后补零到指定字节数 (仍按内容判为图片)."""
    data = _png(color)
    assert size >= len(data)
    return data + b"\0" * (size - len(data))


@pytest.fixture
def fake_placeholder(monkeypatch: pytest.MonkeyPatch) -> bytes:
    """把一张测试图登记进占位表 (host ``s``), 返回它的字节."""
    content = _img(300, "green")
    rule = HostRule(hosts=("s",), source="test", sha256={_sha(content): len(content)})
    monkeypatch.setattr(ph, "HOST_RULES", (*ph.HOST_RULES, rule))
    return content


class TestTable:
    def test_builtin_hashes_and_sizes(self) -> None:
        shas = ph.known_placeholder_sha256()
        for sha in (
            "efea457c7fc0fae1eb0ec93f4f719189e38b0679cac47c11b829740d9b5675d8",
            "bab44c4ce93636bf4b39e7cf93b2695587c912a8ef25c913d6da257cece2200b",
            "ecb1841dd147c6b7e0b092ea390a17ebee3ab0965f5e88a610965769214f5a75",
            "373c167c1e71cf0740cfad63dcec89641dd33ca69fe19a31e4ba6449759f35b8",  # DMM 「NOW PRINTING」海报版 (3424 B)
            "a700fd11beb1e27949f7e4ef67e0e06b232c672fae5c4bd2c65f45db17bfe0f9",
        ):
            assert sha in shas
        assert placeholder_sizes(DMM_IMG) == {2732, 3154, 3424, 19378}
        assert placeholder_sizes("https://cdn.up-timely.com/x.jpg") == {4903}
        assert placeholder_sizes("https://elsewhere.example/x.jpg") == frozenset()

    @pytest.mark.parametrize(
        ("url", "expected"),
        [
            ("https://pics.dmm.com/mono/noimage/movie/adult_pl.jpg", True),  # /noimage/ (DMM)
            ("https://pics.dmm.com/mono/noimage/movie/adult_ps.jpg", True),
            ("https://imgsrc.dmm.com/x/now_printing/now_printing.jpg?q=88&w=800&h=800", True),
            ("https://cdn.up-timely.com/noimage.png", True),  # /noimage.
            ("https://pics.dmm.co.jp/mono/actjpgs/printing.jpg", True),  # 原网址直接 200 的 printing.jpg
            ("https://other.example/printing.jpg", False),  # /printing.jpg 只对 DMM 认
            ("https://other.example/a/now_printing/b.jpg", True),  # 通用标记兜底新站
            ("https://pics.dmm.co.jp/mono/movie/adult/abc/abcpl.jpg", False),
            ("https://image.mgstage.com/images/x/pb_e_x.jpg", False),
        ],
    )
    def test_is_placeholder_url(self, url: str, expected: bool) -> None:
        assert is_placeholder_url(url) is expected

    @pytest.mark.parametrize(
        ("url", "status", "ctype", "expected"),
        [
            ("https://awsimgsrc.dmm.co.jp/x.jpg", 404, "image/jpeg", True),  # 404 带图片正文也算
            ("https://cc3001.dmm.co.jp/x.mp4", 404, "text/html", True),
            ("https://anything.example/x", 410, None, True),
            ("https://image.mgstage.com/x.jpg", 403, "application/xml", True),  # S3 风格
            ("https://www.prestige-av.com/x.jpg", 403, "application/xml; charset=utf-8", True),
            ("https://www.javbus.com/x.jpg", 403, "text/html", False),  # 拦截还是不存在分不清
            ("https://www.minnano-av.com/x.jpg", 403, "text/html", False),
            ("https://www.javbus.com/x.jpg", 403, "application/xml", False),  # 不是 S3 风格主机
            ("https://pics.dmm.co.jp/x.jpg", 403, "application/xml", False),
            ("https://pics.dmm.co.jp/x.jpg", 200, "image/jpeg", False),
            ("https://pics.dmm.co.jp/x.jpg", None, None, False),
        ],
    )
    def test_is_source_gone(self, url: str, status: int | None, ctype: str | None, expected: bool) -> None:
        assert is_source_gone(url, status, ctype) is expected


class TestDownloadRejection:
    @pytest.mark.asyncio
    async def test_404_with_image_body_is_gone_and_stores_nothing(self, resource_store: ResourceStore) -> None:
        client = _Client(_png())
        client.fail_status = [404]
        assert await resource_store.acquire(IMG, _wc(client)) is None
        assert await resource_store.get_by_url(IMG) is None

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "final",
        [
            "https://pics.dmm.com/mono/noimage/movie/adult_pl.jpg",
            "https://imgsrc.dmm.com/x/now_printing/now_printing.jpg?q=88",
            "https://cdn.up-timely.com/noimage.png",
        ],
    )
    async def test_redirect_to_placeholder_url_rejected_on_first_download(
        self, resource_store: ResourceStore, final: str
    ) -> None:
        client = _Client(_png())
        client.redirect_to = final
        assert await resource_store.acquire(IMG, _wc(client)) is None
        assert await resource_store.get_by_url(IMG) is None

    @pytest.mark.asyncio
    async def test_known_placeholder_hash_rejected_on_first_download(
        self, resource_store: ResourceStore, fake_placeholder: bytes
    ) -> None:
        client = _Client(fake_placeholder)
        assert await resource_store.acquire(IMG, _wc(client)) is None
        assert await resource_store.get_by_url(IMG) is None
        assert not list((resource_store.data_dir / "resources").rglob("*.jpg"))

    @pytest.mark.asyncio
    async def test_user_confirmed_placeholder_hash_rejected(self, resource_store: ResourceStore) -> None:
        content = _img(500)
        resource_store.ledger.confirm(_sha(content), "placeholder")
        assert await resource_store.acquire(IMG, _wc(_Client(content))) is None

    @pytest.mark.asyncio
    async def test_redownload_getting_placeholder_does_not_replace(
        self, resource_store: ResourceStore, fake_placeholder: bytes
    ) -> None:
        client = _Client(_png())
        path = await resource_store.acquire(IMG, _wc(client))
        assert path is not None
        await _age_check(resource_store, IMG, 48)
        client.head = RemoteInfo(len(_png()) + 5, "e2", "lm1", None)  # 远端「变了」
        client.content = fake_placeholder
        assert await resource_store.acquire(IMG, _wc(client), recheck_hours=24) == path
        assert path.read_bytes() == _png()
        row = await _row(resource_store, IMG)
        assert row.content_hash == _sha(_png())
        assert "history" not in row.meta
        assert row.meta["remote"]["check"] == "source_gone"
        # 节流: 刚核对过, 不再发 HEAD / GET
        before = len(client.downloads)
        await resource_store.acquire(IMG, _wc(client), recheck_hours=24)
        assert len(client.downloads) == before


class TestHeadGone:
    async def _stored(self, store: ResourceStore, url: str) -> tuple[_Client, Path]:
        client = _Client(_png())
        path = await store.acquire(url, _wc(client))
        assert path is not None
        await _age_check(store, url, 48)
        return client, path

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("url", "head"),
        [
            ("https://awsimgsrc.dmm.co.jp/a.jpg", RemoteInfo(None, None, None, None, 404, "image/jpeg")),
            ("https://cc3001.dmm.co.jp/a.jpg", RemoteInfo(None, None, None, None, 410, "text/html")),
            ("https://image.mgstage.com/a.jpg", RemoteInfo(None, None, None, None, 403, "application/xml")),
            ("https://www.prestige-av.com/a.jpg", RemoteInfo(None, None, None, None, 403, "application/xml")),
            # HEAD 跟到占位图: 终址命中标记 (302 到 /noimage/)
            (
                "https://pics.dmm.co.jp/a.jpg",
                RemoteInfo(2732, None, None, "https://pics.dmm.com/mono/noimage/x.jpg", 200),
            ),
            (
                "https://pics.dmm.co.jp/b.jpg",
                RemoteInfo(19378, None, None, "https://imgsrc.dmm.com/now_printing/a.jpg", 200),
            ),
            (
                "https://cdn.up-timely.com/a.jpg",
                RemoteInfo(4903, None, None, "https://cdn.up-timely.com/noimage.png", 200),
            ),
        ],
    )
    async def test_source_gone_keeps_everything(
        self, resource_store: ResourceStore, url: str, head: RemoteInfo
    ) -> None:
        client, path = await self._stored(resource_store, url)
        client.head = head
        assert await resource_store.acquire(url, _wc(client), recheck_hours=24) == path
        assert len(client.downloads) == 1  # 不重下
        assert path.read_bytes() == _png()
        row = await _row(resource_store, url)
        assert row.meta["remote"]["check"] == "source_gone"
        assert row.meta["remote"]["detail"]
        assert row.meta["remote"]["length"] == len(_png())  # 旧所知不丢
        assert "history" not in row.meta

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "url", ["https://www.javbus.com/a.jpg", "https://www.minnano-av.com/a.jpg", "https://pics.dmm.co.jp/a.jpg"]
    )
    async def test_403_html_or_non_s3_is_unverifiable(self, resource_store: ResourceStore, url: str) -> None:
        client, path = await self._stored(resource_store, url)
        client.head = RemoteInfo(None, None, None, None, 403, "text/html")
        assert await resource_store.acquire(url, _wc(client), recheck_hours=24) == path
        assert len(client.downloads) == 1
        remote = (await _row(resource_store, url)).meta["remote"]
        assert remote["check"] == "unverifiable"
        assert remote["detail"] == {"status": 403}

    @pytest.mark.asyncio
    async def test_405_is_unverifiable_not_gone(self, resource_store: ResourceStore) -> None:
        client, path = await self._stored(resource_store, DMM_IMG)
        client.head = RemoteInfo(None, None, None, None, 405, None)
        assert await resource_store.acquire(DMM_IMG, _wc(client), recheck_hours=24) == path
        assert (await _row(resource_store, DMM_IMG)).meta["remote"]["check"] == "unverifiable"

    @pytest.mark.asyncio
    async def test_head_length_equal_to_known_placeholder_size_is_gone(self, resource_store: ResourceStore) -> None:
        client, path = await self._stored(resource_store, DMM_IMG)
        client.head = RemoteInfo(2732, "x", "y", DMM_IMG, 200)  # 与库里所知长度不同, 恰是 DMM 占位图大小
        assert await resource_store.acquire(DMM_IMG, _wc(client), recheck_hours=24) == path
        assert len(client.downloads) == 1
        remote = (await _row(resource_store, DMM_IMG)).meta["remote"]
        assert remote["check"] == "source_gone"
        assert remote["detail"] == {"length": 2732}

    @pytest.mark.asyncio
    async def test_gone_check_is_throttled(self, resource_store: ResourceStore) -> None:
        client, _path = await self._stored(resource_store, DMM_IMG)
        client.head = RemoteInfo(None, None, None, None, 404, None)
        await resource_store.acquire(DMM_IMG, _wc(client), recheck_hours=24)
        await resource_store.acquire(DMM_IMG, _wc(client), recheck_hours=24)
        assert len(client.heads) == 1


class TestStoredPlaceholderRow:
    async def _plant(self, store: ResourceStore, url: str, content: bytes) -> Path:
        """先按普通图存下 (表里还没有它), 再把它登记成占位图: 模拟「库里早已存了占位图」."""
        client = _Client(content)
        path = await store.acquire(url, _wc(client))
        assert path is not None
        return path

    @pytest.mark.asyncio
    async def test_resolve_misses_and_marks_without_deleting(
        self, resource_store: ResourceStore, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        content = _img(400, "green")
        path = await self._plant(resource_store, IMG, content)
        rule = HostRule(hosts=("s",), source="test", sha256={_sha(content): len(content)})
        monkeypatch.setattr(ph, "HOST_RULES", (*ph.HOST_RULES, rule))
        assert await resource_store.resolve(IMG) is None
        row = await _row(resource_store, IMG)
        assert row.meta["placeholder"]["sha256"] == _sha(content)
        assert row.meta["placeholder"]["detected_at"]
        assert path.exists()  # 不删文件
        assert await resource_store.get_by_url(IMG) is not None  # 不删行

    @pytest.mark.asyncio
    async def test_acquire_returns_none_chain_continues_and_throttles(
        self, resource_store: ResourceStore, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        content = _img(400, "green")
        path = await self._plant(resource_store, IMG, content)
        rule = HostRule(hosts=("s",), source="test", sha256={_sha(content): len(content)})
        monkeypatch.setattr(ph, "HOST_RULES", (*ph.HOST_RULES, rule))
        client = _Client(content)  # 上游仍给占位图
        other = _Client(_png("blue"))
        assert await resource_store.acquire(IMG, _wc(client)) is None  # 重试下载, 仍是占位图: 不替换
        assert path.read_bytes() == content
        assert len(client.downloads) == 1
        assert await resource_store.acquire(IMG, _wc(client)) is None
        assert len(client.downloads) == 1  # 刚试过: 节流
        # 候选链: 占位行当没有, 下一个候选取到正常图
        result = await resource_store.acquire_first([IMG, "https://s/next.jpg"], _wc(other))
        assert result.success
        assert result.used_url == "https://s/next.jpg"

    @pytest.mark.asyncio
    async def test_real_image_later_replaces_placeholder_and_clears_mark(
        self, resource_store: ResourceStore, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        content = _img(400, "green")
        await self._plant(resource_store, IMG, content)
        rule = HostRule(hosts=("s",), source="test", sha256={_sha(content): len(content)})
        monkeypatch.setattr(ph, "HOST_RULES", (*ph.HOST_RULES, rule))
        assert await resource_store.resolve(IMG) is None
        real = _Client(_png("blue"))
        path = await resource_store.acquire(IMG, _wc(real), recheck_hours=0)
        assert path is not None
        assert path.read_bytes() == _png("blue")
        row = await _row(resource_store, IMG)
        assert "placeholder" not in row.meta
        assert row.meta["history"][-1]["reason"] == "placeholder_replaced"
        assert row.meta["history"][-1]["placeholder"]["sha256"] == _sha(content)
        assert await resource_store.resolve(IMG) == path


class TestTrailer:
    @pytest.mark.asyncio
    async def test_404_never_removes_or_changes_existing_record(self, resource_store: ResourceStore) -> None:
        client = _Client(b"video-bytes")
        assert await resource_store.acquire(VID, _wc(client), kind="video") is not None
        row = await _row(resource_store, VID)
        async with resource_store._write_session() as session:
            assert await resource_store._offload_locked(session, row, "age") is not None
        before = (await _row(resource_store, VID)).meta
        gone = _Client(b"")
        gone.fail_status = [404]  # 远端预告已下架
        assert await resource_store.acquire(VID, _wc(gone), kind="video") is None
        after = await _row(resource_store, VID)
        assert after.meta == before
        assert after.meta["local"]["state"] == "offloaded"
        assert await resource_store.known_offloaded(VID, kind="video")

    @pytest.mark.asyncio
    async def test_first_download_404_creates_no_record(self, resource_store: ResourceStore) -> None:
        gone = _Client(b"")
        gone.fail_status = [404]
        assert await resource_store.acquire(VID, _wc(gone), kind="video") is None
        assert await resource_store.get_by_url(VID) is None

    @pytest.mark.asyncio
    async def test_video_is_not_judged_by_size(self, resource_store: ResourceStore) -> None:
        policy = SizePolicy(min_bytes={"cover": 10**9}, min_ratio=0.9)
        client = _Client(b"tiny")
        assert await resource_store.acquire(VID, _wc(client), kind="video", size_policy=policy) is not None


class TestScanEvaluation:
    def test_known_placeholder_and_size_rules(self, fake_placeholder: bytes) -> None:
        sha_ph = _sha(fake_placeholder)
        rows = [
            RowInfo("https://s/ph.jpg", 300, sha_ph),
            RowInfo("https://s/cover-small.jpg", 7000, "a" * 64),
            RowInfo("https://s/cover-ok.jpg", 130_000, "b" * 64),
            RowInfo("https://s/actor.jpg", 3000, "c" * 64),  # 演员头像小是正常的
            RowInfo("https://s/poster-small.jpg", 3000, "d" * 64),
            RowInfo("https://s/normal-listed.jpg", 3000, "e" * 64),
            RowInfo("derived:abc:crop:0.7", 10, sha_ph),  # 派生资源不扫
            RowInfo("https://s/unreferenced.jpg", 100, "f" * 64),  # 没人引用: 类别未知, 不按大小判
        ]
        usages = {
            "https://s/ph.jpg": [Usage("actor", "image_urls", actor="某某")],
            "https://s/cover-small.jpg": [Usage("cover", "thumb_urls", number="ABC-001")],
            "https://s/cover-ok.jpg": [Usage("cover", "thumb_urls", number="ABC-002")],
            "https://s/actor.jpg": [Usage("actor", "image_urls", actor="某某")],
            "https://s/poster-small.jpg": [Usage("poster", "poster_urls", number="ABC-003")],
            "https://s/normal-listed.jpg": [Usage("poster", "poster_urls", number="ABC-004")],
        }
        report = evaluate_rows(rows, usages, policy=SizePolicy(), confirmed_normal=frozenset({"e" * 64}))
        assert report.scanned == 7
        assert [h.url for h in report.placeholders] == ["https://s/ph.jpg"]
        assert report.placeholders[0].usages[0].actor == "某某"
        assert {h.url for h in report.suspects} == {"https://s/cover-small.jpg", "https://s/poster-small.jpg"}


class TestSizeRules:
    @pytest.mark.asyncio
    @pytest.mark.parametrize(("kind", "floor"), [("cover", 20000), ("poster", 6000), ("fanart", 8000)])
    async def test_default_floor_per_kind(self, resource_store: ResourceStore, kind: str, floor: int) -> None:
        policy = SizePolicy(fanart_min_long_side=0)  # 本用例只看字节下限; 测试图只有 8x8, 剧照长边下限另有用例
        small = _Client(_img(floor - 1))
        assert await resource_store.acquire(IMG, _wc(small), kind=kind, size_policy=policy) is None  # type: ignore[arg-type]
        assert await resource_store.get_by_url(IMG) is None
        exact = _Client(_img(floor))
        assert await resource_store.acquire("https://s/b.jpg", _wc(exact), kind=kind, size_policy=policy) is not None  # type: ignore[arg-type]

    @pytest.mark.asyncio
    @pytest.mark.parametrize("kind", ["actor", "other"])
    async def test_actor_and_other_are_not_judged_by_size(self, resource_store: ResourceStore, kind: str) -> None:
        client = _Client(_img(2800))
        assert await resource_store.acquire(IMG, _wc(client), kind=kind, size_policy=SizePolicy()) is not None  # type: ignore[arg-type]

    @pytest.mark.asyncio
    async def test_no_policy_no_size_judgement(self, resource_store: ResourceStore) -> None:
        assert await resource_store.acquire(IMG, _wc(_Client(_img(100))), kind="cover") is not None

    @pytest.mark.asyncio
    async def test_custom_floor(self, resource_store: ResourceStore) -> None:
        policy = SizePolicy(min_bytes={"cover": 500})
        assert await resource_store.acquire(IMG, _wc(_Client(_img(499))), kind="cover", size_policy=policy) is None
        assert await resource_store.acquire(IMG, _wc(_Client(_img(500))), kind="cover", size_policy=policy) is not None

    @pytest.mark.asyncio
    async def test_suspect_goes_to_ledger_with_fields(self, resource_store: ResourceStore) -> None:
        content = _img(900)
        assert await resource_store.acquire(IMG, _wc(_Client(content)), kind="cover", size_policy=SizePolicy()) is None
        snap = resource_store.ledger.snapshot()
        entry = snap["suspects"][IMG]
        assert (entry["url"], entry["kind"], entry["size"], entry["sha256"]) == (IMG, "cover", 900, _sha(content))
        assert entry["seen_at"]
        assert entry["reason"] == "min_bytes"
        # 持久化: 新实例读同一个文件
        assert PlaceholderLedger(resource_store.data_dir).snapshot()["suspects"][IMG]["size"] == 900

    @pytest.mark.asyncio
    async def test_confirmed_normal_whitelists(self, resource_store: ResourceStore) -> None:
        content = _img(900)
        policy = SizePolicy()
        assert await resource_store.acquire(IMG, _wc(_Client(content)), kind="cover", size_policy=policy) is None
        assert resource_store.ledger.confirm(_sha(content), "normal") == 1
        assert resource_store.ledger.snapshot()["suspects"] == {}
        assert await resource_store.acquire(IMG, _wc(_Client(content)), kind="cover", size_policy=policy) is not None
        assert resource_store.ledger.snapshot()["suspects"] == {}  # 白名单: 不再算疑似

    @pytest.mark.asyncio
    async def test_confirmed_placeholder_is_treated_as_placeholder(self, resource_store: ResourceStore) -> None:
        content = _img(900)
        policy = SizePolicy()
        await resource_store.acquire(IMG, _wc(_Client(content)), kind="cover", size_policy=policy)
        resource_store.ledger.confirm(_sha(content), "placeholder")
        assert await resource_store.acquire(IMG, _wc(_Client(content)), kind="cover", size_policy=policy) is None
        assert resource_store.ledger.snapshot()["suspects"] == {}  # 已是占位图: 不再进疑似清单
        assert _sha(content) in resource_store.ledger.confirmed_placeholder()

    def test_confirm_can_change_verdict(self, tmp_path: Path) -> None:
        ledger = PlaceholderLedger(tmp_path)
        ledger.confirm("a" * 64, "normal")
        ledger.confirm("a" * 64, "placeholder")
        assert ledger.confirmed_normal() == frozenset()
        assert ledger.confirmed_placeholder() == frozenset({"a" * 64})

    @pytest.mark.asyncio
    @pytest.mark.parametrize(("new_size", "adopted"), [(4000, False), (6000, True)])
    async def test_ratio_on_redownload(self, resource_store: ResourceStore, new_size: int, adopted: bool) -> None:
        policy = SizePolicy(min_bytes={}, min_ratio=0.5)
        old = _img(10000)
        client = _Client(old)
        path = await resource_store.acquire(IMG, _wc(client), kind="poster", size_policy=policy)
        assert path is not None
        await _age_check(resource_store, IMG, 48)
        client.head = RemoteInfo(new_size, "e2", "lm1", None)
        client.content = _img(new_size, "blue")
        got = await resource_store.acquire(IMG, _wc(client), kind="poster", size_policy=policy, recheck_hours=24)
        assert got == path  # 不论采用与否都返回可用的文件
        assert len(client.downloads) == 2
        row = await _row(resource_store, IMG)
        if adopted:
            assert row.size == new_size
            assert row.meta["history"][-1]["reason"] == "remote_changed"
            assert resource_store.ledger.snapshot()["suspects"] == {}
        else:
            assert row.size == 10000  # 不替换旧文件
            assert path.read_bytes() == old
            assert "history" not in row.meta
            suspect = resource_store.ledger.snapshot()["suspects"][IMG]
            assert (suspect["reason"], suspect["old_size"], suspect["size"]) == ("ratio", 10000, new_size)
            assert row.meta["remote"]["check"] == "changed_unfetched"

    @pytest.mark.asyncio
    async def test_custom_ratio(self, resource_store: ResourceStore) -> None:
        old = _img(10000)
        client = _Client(old)
        await resource_store.acquire(IMG, _wc(client), kind="poster")
        await _age_check(resource_store, IMG, 48)
        client.head = RemoteInfo(7000, "e2", "lm1", None)
        client.content = _img(7000, "blue")
        strict = SizePolicy(min_bytes={}, min_ratio=0.8)
        await resource_store.acquire(IMG, _wc(client), kind="poster", size_policy=strict, recheck_hours=24)
        assert (await _row(resource_store, IMG)).size == 10000  # 70% < 80%: 疑似, 不替换

    @pytest.mark.asyncio
    async def test_ratio_not_applied_to_legacy_marker_row(self, resource_store: ResourceStore) -> None:
        """旧就地超分行的记录大小是放大后的: 丢文件后重下的原图小得多也不算疑似."""
        client = _Client(_img(10000))
        path = await resource_store.acquire(IMG, _wc(client))
        assert path is not None
        assert await resource_store.patch_meta(IMG, set_={"sr": {"scale": 2}})
        path.unlink()
        client.content = _img(2000, "blue")
        policy = SizePolicy(min_bytes={}, min_ratio=0.5)
        assert await resource_store.acquire(IMG, _wc(client), kind="poster", size_policy=policy) is not None


class TestExtrafanartKind:
    @pytest.mark.parametrize(
        ("url", "kind"),
        [
            ("https://awsimgsrc.dmm.co.jp/pics_dig/digital/video/abc00123/abc00123jp-5.jpg", "fanart"),
            ("https://pics.dmm.co.jp/digital/video/1nhdtb957/1nhdtb957jp-3.jpg", "fanart"),
            ("https://pics.dmm.co.jp/digital/video/1nhdtb957/1nhdtb957-3.jpg", "other"),  # 小样图
            ("https://pics.dmm.co.jp/digital/video/h_1605stsk159/h_1605stsk159-10.jpg", "other"),
            ("https://image.mgstage.com/images/x/cap_e_1_x-1.jpg", "fanart"),  # 其他站没有这种小样图
            ("https://cdn.up-timely.com/x/y-2.jpg", "fanart"),
        ],
    )
    def test_kind(self, url: str, kind: str) -> None:
        assert ph.extrafanart_kind(url) == kind

    @pytest.mark.asyncio
    async def test_small_dmm_sample_is_not_judged_by_size_in_extrafanart(self, resource_store: ResourceStore) -> None:
        small = _Client(_img(4500))
        policy = SizePolicy()
        urls = {
            "dmm": [
                "https://pics.dmm.co.jp/digital/video/a1/a1-1.jpg",  # 小样图: 正常
                "https://pics.dmm.co.jp/digital/video/a1/a1jp-1.jpg",  # 剧照 < 8000: 疑似
            ]
        }
        paths = await resource_store.acquire_extrafanart(urls, ["dmm"], _wc(small), size_policy=policy)
        assert len(paths) == 1
        assert await resource_store.get_by_url(urls["dmm"][0]) is not None
        assert await resource_store.get_by_url(urls["dmm"][1]) is None


@pytest.mark.asyncio
@pytest.mark.parametrize(("side", "adopted"), [(300, False), (380, True), (800, True)])
async def test_redownload_with_lower_resolution_is_not_adopted(
    resource_store: ResourceStore, side: int, adopted: bool
) -> None:
    """(fork) 同网址换成分辨率明显低的图: 字节数够也不替换 (长边 400 → 300)."""

    def picture(long_side: int, color: str) -> bytes:
        out = io.BytesIO()
        Image.new("RGB", (long_side, long_side // 2), color).save(out, "JPEG")
        return out.getvalue().ljust(10000, b"\0")

    policy = SizePolicy(min_bytes={}, min_ratio=0.5)
    client = _Client(picture(400, "red"))
    path = await resource_store.acquire(IMG, _wc(client), kind="poster", size_policy=policy)
    assert path is not None
    await _age_check(resource_store, IMG, 48)
    client.head = RemoteInfo(9999, "e2", "lm1", None)
    client.content = picture(side, "blue")
    await resource_store.acquire(IMG, _wc(client), kind="poster", size_policy=policy, recheck_hours=24)
    assert (path.read_bytes() == client.content) is adopted
