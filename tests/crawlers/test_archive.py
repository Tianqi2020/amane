"""网页存档取页共用件: 可用性查询、原始页地址、编码解码、请求间隔."""

import asyncio
import itertools
import time
from unittest.mock import AsyncMock

import pytest

from amane.crawlers import archive
from amane.crawlers.archive import Snapshot, decode_html, fetch_snapshot_html, find_snapshot
from amane.crawlers.http import HttpClient
from amane.net.errors import FailureReason, SourceError

URL = "https://www.dmm.co.jp/digital/videoa/-/detail/=/cid=tst00123/"


@pytest.fixture(autouse=True)
def _no_interval(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(archive, "ARCHIVE_MIN_INTERVAL", 0.0)


def _client(web: AsyncMock) -> HttpClient:
    return HttpClient(web=web)


def _closest(**overrides: object) -> dict:
    closest = {"available": True, "status": "200", "timestamp": "20190608123456", "url": "x"}
    closest.update(overrides)
    return {"archived_snapshots": {"closest": closest}}


class TestFindSnapshot:
    @pytest.mark.asyncio
    async def test_available_200_snapshot(self) -> None:
        web = AsyncMock()
        web.get_json.return_value = _closest()
        snapshot = await find_snapshot(_client(web), URL)
        assert snapshot == Snapshot(URL, "20190608123456")
        assert snapshot is not None
        assert snapshot.raw_url == f"https://web.archive.org/web/20190608123456id_/{URL}"
        queried = web.get_json.call_args.args[0]
        assert queried.startswith("https://archive.org/wayback/available?url=")
        assert "cid%3Dtst00123" in queried

    @pytest.mark.parametrize(
        "payload",
        [
            {"archived_snapshots": {}},
            {},
            _closest(available=False),
            _closest(status="302"),
            _closest(status="404"),
            _closest(timestamp="2019"),
            ["not", "a", "dict"],
        ],
    )
    @pytest.mark.asyncio
    async def test_no_usable_snapshot(self, payload: object) -> None:
        web = AsyncMock()
        web.get_json.return_value = payload
        assert await find_snapshot(_client(web), URL) is None


class TestFetchSnapshotHtml:
    @pytest.mark.asyncio
    async def test_fetches_raw_page_and_decodes(self) -> None:
        web = AsyncMock()
        web.get_bytes.return_value = '<meta charset="utf-8"><h1>題名</h1>'.encode()
        snapshot = Snapshot(URL, "20190608123456")
        html = await fetch_snapshot_html(_client(web), snapshot)
        assert "題名" in html
        assert web.get_bytes.call_args.args[0] == snapshot.raw_url

    @pytest.mark.asyncio
    async def test_empty_body_is_an_error(self) -> None:
        web = AsyncMock()
        web.get_bytes.return_value = b""
        with pytest.raises(SourceError):
            await fetch_snapshot_html(_client(web), Snapshot(URL, "20190608123456"))


class TestDecodeHtml:
    def test_euc_jp_declared(self) -> None:
        raw = '<meta http-equiv="Content-Type" content="text/html; charset=EUC-JP"><p>日本語のテスト</p>'.encode(
            "euc_jp"
        )
        assert "日本語のテスト" in decode_html(raw)

    def test_euc_jp_with_wrong_declaration_falls_back(self) -> None:
        raw = '<meta charset="UTF-8"><p>日本語のテスト</p>'.encode("euc_jp")
        assert "日本語のテスト" in decode_html(raw)

    def test_undeclared_utf8(self) -> None:
        assert "日本語" in decode_html("<p>日本語</p>".encode())

    def test_shift_jis_declared(self) -> None:
        raw = '<meta charset="Shift_JIS"><p>日本語のテスト</p>'.encode("cp932")
        assert "日本語のテスト" in decode_html(raw)

    def test_unknown_declaration_is_ignored(self) -> None:
        assert "日本語" in decode_html('<meta charset="x-nope"><p>日本語</p>'.encode())

    def test_garbage_never_raises(self) -> None:
        assert isinstance(decode_html(b"\xff\xfe\x00\x81"), str)


class TestGate:
    @pytest.mark.asyncio
    async def test_requests_are_serialized_and_spaced(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(archive, "ARCHIVE_MIN_INTERVAL", 0.05)
        web = AsyncMock()
        stamps: list[float] = []

        async def get_json(url: str, **_: object) -> dict:
            stamps.append(time.monotonic())
            return {"archived_snapshots": {}}

        web.get_json.side_effect = get_json
        client = _client(web)
        await asyncio.gather(*(find_snapshot(client, URL) for _ in range(3)))
        assert len(stamps) == 3
        assert all(b - a >= 0.045 for a, b in itertools.pairwise(stamps))


def test_archive_reference_from_a_snapshot() -> None:
    from amane.crawlers.archive import Snapshot, attach_snapshot
    from amane.crawlers.models import MediaMetadata

    snapshot = Snapshot("https://www.dmm.co.jp/x/", "20200304050607")
    assert snapshot.page_url == "https://web.archive.org/web/20200304050607/https://www.dmm.co.jp/x/"
    assert snapshot.archived_at == "2020-03-04T05:06:07Z"
    meta = attach_snapshot(MediaMetadata(number="A-1", source_url="https://www.dmm.co.jp/x/"), snapshot)
    assert meta.source_url == snapshot.page_url
    assert meta.archive is not None and meta.archive.original_url == "https://www.dmm.co.jp/x/"
    # 旧快照没有 archive 键, 读取照常; 带 archive 的快照来回序列化不丢.
    assert MediaMetadata.model_validate({"number": "A-1"}).archive is None
    assert MediaMetadata.model_validate(meta.model_dump()).archive == meta.archive


class TestFindSnapshotsByPrefix:
    @pytest.mark.asyncio
    async def test_keeps_accepted_200_rows_newest_first(self) -> None:
        web = AsyncMock()
        base = "http://example.invalid/works/a001"
        web.get_bytes.return_value = "\n".join(
            [
                f"20180101000000 200 100 {base}/",
                f"20210101000000 200 100 {base}/index.html",
                f"20220101000000 200 100 {base}/detail.html",
                f"20230101000000 302 100 {base}/",
                f"2024 200 100 {base}/",
                f"20250101000000 200 - {base}/",
                "20250101000000 200 100",
            ]
        ).encode()
        found = await archive.find_snapshots_cdx_prefix(
            _client(web), "example.invalid/works/a001", lambda url: not url.endswith("detail.html")
        )
        assert found == [
            Snapshot(f"{base}/", "20250101000000"),
            Snapshot(f"{base}/index.html", "20210101000000"),
            Snapshot(f"{base}/", "20180101000000"),
        ]
        queried = web.get_bytes.call_args.args[0]
        assert queried.startswith(archive.CDX_ENDPOINT)
        assert "matchType=prefix" in queried and "fl=timestamp%2Cstatuscode%2Clength%2Coriginal" in queried

    @pytest.mark.asyncio
    async def test_no_rows_is_empty(self) -> None:
        web = AsyncMock()
        web.get_bytes.return_value = b""
        assert await archive.find_snapshots_cdx_prefix(_client(web), "example.invalid/x", lambda _: True) == []


@pytest.mark.asyncio
@pytest.mark.parametrize("body", [b"<html>maintenance</html>", b"java.lang.IllegalStateException: boom\n"])
async def test_cdx_answer_that_is_not_a_listing_is_a_temporary_failure(body: bytes) -> None:
    web = AsyncMock()
    web.get_bytes.return_value = body
    with pytest.raises(SourceError) as exact:
        await archive.find_snapshots_cdx(_client(web), URL)
    with pytest.raises(SourceError) as prefixed:
        await archive.find_snapshots_cdx_prefix(_client(web), URL, lambda _: True)
    assert exact.value.reason is FailureReason.SERVER_ERROR
    assert prefixed.value.reason is FailureReason.SERVER_ERROR


@pytest.mark.asyncio
@pytest.mark.parametrize("body", [b"", b"\n", b"[]"])
async def test_empty_cdx_answer_means_no_snapshot(body: bytes) -> None:
    web = AsyncMock()
    web.get_bytes.return_value = body
    assert await archive.find_snapshots_cdx(_client(web), URL) == []
    assert await archive.find_snapshots_cdx_prefix(_client(web), URL, lambda _: True) == []
