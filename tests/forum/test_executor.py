"""执行器: 假站点 (``FakeGateway``) + 真实片库 (SQLite). 间隔用可注入的睡眠与随机数, 不真等."""

from __future__ import annotations

import io
import zipfile
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import TYPE_CHECKING, Any

import pytest

from amane.config import ForumConfig
from amane.db.javlibrary_sync_models import JavlibraryWantedEntry
from amane.db.repos import ResourceRow, TrackingRow
from amane.enums import ForumQuality
from amane.forum.errors import ForumStopped, ItemFailed, StopReason
from amane.forum.executor import MAX_CONSECUTIVE_FAILURES, ForumExecutor
from amane.forum.gateway import Downloaded
from amane.forum.parse import Attachment, BoardQuota, ResourcePage, SearchHit, Wallet
from amane.forum.plan import BEIJING, ORIGIN_MANUAL, ORIGIN_WANTED

if TYPE_CHECKING:
    from collections.abc import Callable

    from amane.db.repository import Repository

LENIENT: dict[str, Any] = {"stop_min_quality": ForumQuality.UNKNOWN, "stop_require_subtitle": False}
"""旧用例只关心「找到链接就停」: 停止条件放到最宽 (任何清晰度、不要字幕); 停止条件本身见 test_target.py 与下面的用例."""

pytestmark = pytest.mark.asyncio(loop_scope="function")


NOW = datetime(2026, 12, 16, 12, 0, tzinfo=UTC)
MAGNET = "magnet:?xt=urn:btih:" + "b" * 40
BOARD = "b-hd"


def zip_with(text: str) -> bytes:
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        archive.writestr("links.txt", text)
    return buffer.getvalue()


@dataclass
class Post:
    title: str
    board: str = BOARD
    payload: bytes = field(default_factory=lambda: zip_with(MAGNET))
    filename: str = "x.zip"
    remaining: int | None = None


class FakeGateway:
    def __init__(
        self,
        posts: dict[str, list[tuple[str, Post]]] | None = None,
        *,
        wallet: Wallet | None = None,
        stop_on_search: StopReason | None = None,
        fail_search: bool = False,
        fail_download: bool = False,
    ) -> None:
        self.posts = posts or {}
        self.wallet = wallet or Wallet({BOARD: BoardQuota("高清有碼", 55, 0)}, NOW + timedelta(hours=6), 0)
        self.stop_on_search = stop_on_search
        self.fail_search = fail_search
        self.fail_download = fail_download
        self.searches: list[str] = []
        self.downloads: list[str] = []
        self.closed = False

    async def fetch_wallet(self) -> Wallet:
        return self.wallet

    async def search(self, number: str) -> list[SearchHit]:
        self.searches.append(number)
        if self.stop_on_search is not None:
            raise ForumStopped(self.stop_on_search)
        if self.fail_search:
            raise ItemFailed("search_timeout")
        return [SearchHit(rid, post.board, "板块", post.title) for rid, post in self.posts.get(number, [])]

    async def download(self, resource_id: str, dest_dir: Path, *, allow: Callable[[ResourcePage], bool]) -> Downloaded:
        post = next(p for posts in self.posts.values() for rid, p in posts if rid == resource_id)
        page = ResourcePage(post.board, "板块", (Attachment("s1", post.filename, "1 KB"),), post.remaining)
        if self.fail_download:
            raise ItemFailed("download_failed")
        if not allow(page):
            return Downloaded(page, None)
        self.downloads.append(resource_id)
        dest_dir.mkdir(parents=True, exist_ok=True)
        path = dest_dir / post.filename
        path.write_bytes(post.payload)
        return Downloaded(page, path)

    async def aclose(self) -> None:
        self.closed = True


def make(
    repo: Repository,
    gateway: FakeGateway,
    tmp_path: Path,
    cfg: ForumConfig | None = None,
    *,
    pick_low: bool = False,
    **kw: object,
) -> tuple[ForumExecutor, list[float]]:
    sleeps: list[float] = []

    async def sleep(seconds: float) -> None:
        sleeps.append(seconds)

    executor = ForumExecutor(
        repo,
        gateway,
        cfg or ForumConfig(enabled=True, **LENIENT),
        data_dir=tmp_path,
        sleep=sleep,
        uniform=lambda low, high: low if pick_low else high,
        now=lambda: NOW,
        **kw,  # type: ignore[arg-type]
    )
    return executor, sleeps


async def add_manual(repo: Repository, *numbers: str) -> None:
    await repo.forum_tracking_save(
        [TrackingRow(n, ORIGIN_MANUAL, None, NOW, NOW, stop_after=NOW + timedelta(days=90)) for n in numbers]
    )


async def test_found_downloads_extracts_links_and_stops_tracking(repo: Repository, tmp_path: Path) -> None:
    gateway = FakeGateway({"SSIS-961": [("r1", Post("[SSIS-961] 標題")), ("r9", Post("ABC-001 別的片"))]})
    await add_manual(repo, "SSIS-961")
    executor, _ = make(repo, gateway, tmp_path)
    report = await executor.run()
    assert (report.searched, report.candidates, report.downloaded, report.links) == (1, 1, 1, 1)
    assert report.found_numbers == ["SSIS-961"] and report.stopped is None
    row = await repo.forum_tracking_get("SSIS-961")
    assert row is not None and row.found and row.next_search_at is None and row.last_result == "found"
    assert (tmp_path / "forum-downloads" / "SSIS-961" / "r1" / "x.zip").is_file()
    items, total = await repo.forum_links_page(number=None, sources=None, limit=10, offset=0)
    assert total == 1 and items[0].value == MAGNET and items[0].source == "magnet"
    assert report.boards[0].used == 1 and report.boards[0].remaining == 54


async def test_post_is_downloaded_only_once(repo: Repository, tmp_path: Path) -> None:
    gateway = FakeGateway({"SSIS-961": [("r1", Post("SSIS-961"))]})
    await add_manual(repo, "SSIS-961")
    first, _ = make(repo, gateway, tmp_path)
    await first.run()
    await add_manual(repo, "SSIS-961")  # 重新到期 (比如用户又手动添加)
    second, _ = make(repo, gateway, tmp_path)
    report = await second.run()
    assert gateway.downloads == ["r1"]
    assert report.downloaded == 0


async def test_no_candidates_retries_in_a_week(repo: Repository, tmp_path: Path) -> None:
    gateway = FakeGateway({"SSIS-961": [("r1", Post("ABC-001"))]})
    await add_manual(repo, "SSIS-961")
    executor, _ = make(repo, gateway, tmp_path)
    report = await executor.run()
    assert report.candidates == 0 and gateway.downloads == []
    row = await repo.forum_tracking_get("SSIS-961")
    assert row is not None and not row.found and row.last_result == "no_candidates"
    assert row.next_search_at == datetime(2026, 12, 23, 0, 0, tzinfo=BEIJING)


async def test_post_without_links_does_not_count_as_found(repo: Repository, tmp_path: Path) -> None:
    gateway = FakeGateway({"SSIS-961": [("r1", Post("SSIS-961 字幕", payload=zip_with("沒有任何連結")))]})
    await add_manual(repo, "SSIS-961")
    executor, _ = make(repo, gateway, tmp_path)
    report = await executor.run()
    assert report.downloaded == 1 and report.links == 0 and report.found_numbers == []
    row = await repo.forum_tracking_get("SSIS-961")
    assert row is not None and not row.found and row.last_result == "no_links"
    assert row.next_search_at == datetime(2026, 12, 23, 0, 0, tzinfo=BEIJING)


async def test_board_quota_exhausted_skips_and_retries_after_beijing_midnight(repo: Repository, tmp_path: Path) -> None:
    wallet = Wallet({BOARD: BoardQuota("高清有碼", 55, 55)}, NOW + timedelta(hours=6), 55)
    gateway = FakeGateway({"SSIS-961": [("r1", Post("SSIS-961"))]}, wallet=wallet)
    await add_manual(repo, "SSIS-961")
    executor, _ = make(repo, gateway, tmp_path)
    report = await executor.run()
    assert report.skipped_quota == 1 and report.downloaded == 0 and gateway.downloads == []
    row = await repo.forum_tracking_get("SSIS-961")
    assert row is not None and row.last_result == "quota_skipped"
    assert row.next_search_at == datetime(2026, 12, 17, 0, 0, tzinfo=UTC) - timedelta(hours=8)


async def test_daily_limit_setting_caps_below_site_limit(repo: Repository, tmp_path: Path) -> None:
    gateway = FakeGateway({"AAA-001": [("r1", Post("AAA-001"))], "AAA-002": [("r2", Post("AAA-002"))]})
    await add_manual(repo, "AAA-001", "AAA-002")
    executor, _ = make(repo, gateway, tmp_path, ForumConfig(enabled=True, **LENIENT, daily_limit_per_board=1))
    report = await executor.run()
    assert gateway.downloads == ["r1"] and report.skipped_quota == 1
    zero, _ = make(
        repo,
        FakeGateway({"AAA-003": [("r3", Post("AAA-003"))]}),
        tmp_path,
        ForumConfig(enabled=True, **LENIENT, daily_limit_per_board=0),
    )
    await add_manual(repo, "AAA-003")
    assert (await zero.run()).downloaded == 0


async def test_tight_limit_goes_to_the_post_ranked_first(repo: Repository, tmp_path: Path) -> None:
    """(Q608) 限额只够一帖时, 下的是按清晰度排第一的帖, 不是搜索结果里的第一帖."""
    posts = [("low", Post("SSIS-961 720p")), ("top", Post("SSIS-961 4K")), ("mid", Post("SSIS-961 1080p"))]
    gateway = FakeGateway({"SSIS-961": posts})
    await add_manual(repo, "SSIS-961")
    executor, _ = make(repo, gateway, tmp_path, ForumConfig(enabled=True, **LENIENT, daily_limit_per_board=1))
    await executor.run()
    assert gateway.downloads == ["top"]


async def test_page_says_no_remaining_skips_without_downloading(repo: Repository, tmp_path: Path) -> None:
    gateway = FakeGateway({"SSIS-961": [("r1", Post("SSIS-961", remaining=0))]})
    await add_manual(repo, "SSIS-961")
    executor, _ = make(repo, gateway, tmp_path)
    report = await executor.run()
    assert report.skipped_quota == 1 and gateway.downloads == []


@pytest.mark.parametrize("reason", [StopReason.CHALLENGE_REQUIRED, StopReason.LOGIN_REQUIRED])
async def test_challenge_or_login_failure_stops_whole_task(
    repo: Repository, tmp_path: Path, reason: StopReason
) -> None:
    gateway = FakeGateway(stop_on_search=reason)
    await add_manual(repo, "AAA-001", "AAA-002")
    executor, _ = make(repo, gateway, tmp_path)
    report = await executor.run()
    assert report.stopped is reason
    assert gateway.searches == ["AAA-001"]  # 不再碰第二个番号
    row = await repo.forum_tracking_get("AAA-001")
    assert row is not None and row.last_searched_at is None  # 没搜成, 下次接着来


async def test_consecutive_failures_stop_the_task(repo: Repository, tmp_path: Path) -> None:
    numbers = [f"AAA-{i:03d}" for i in range(1, MAX_CONSECUTIVE_FAILURES + 3)]
    gateway = FakeGateway(fail_search=True)
    await add_manual(repo, *numbers)
    executor, _ = make(repo, gateway, tmp_path)
    report = await executor.run()
    assert report.stopped is StopReason.TOO_MANY_FAILURES
    assert len(gateway.searches) == MAX_CONSECUTIVE_FAILURES
    assert report.failures == {"search_timeout": MAX_CONSECUTIVE_FAILURES}
    row = await repo.forum_tracking_get(numbers[0])
    assert row is not None and row.last_result == "failed"


async def test_download_failure_is_recorded_and_retried_next_day(repo: Repository, tmp_path: Path) -> None:
    gateway = FakeGateway({"SSIS-961": [("r1", Post("SSIS-961"))]}, fail_download=True)
    await add_manual(repo, "SSIS-961")
    executor, _ = make(repo, gateway, tmp_path)
    report = await executor.run()
    assert report.failures == {"download_failed": 1} and report.stopped is None
    resource = await repo.forum_resource_get("r1")
    assert resource is not None and resource.downloaded_at is None and resource.last_error == "download_failed"
    row = await repo.forum_tracking_get("SSIS-961")
    assert row is not None and row.last_result == "failed" and row.next_search_at is not None
    assert row.next_search_at < NOW + timedelta(days=7)


async def test_malicious_attachment_is_rejected_but_post_is_remembered(repo: Repository, tmp_path: Path) -> None:
    gateway = FakeGateway({"SSIS-961": [("r1", Post("SSIS-961", payload=b"PK\x03\x04junk"))]})
    await add_manual(repo, "SSIS-961")
    executor, _ = make(repo, gateway, tmp_path)
    report = await executor.run()
    assert report.failures == {"archive_bad_archive": 1}
    resource = await repo.forum_resource_get("r1")
    assert resource is not None and resource.downloaded_at is not None and resource.last_error == "archive_bad_archive"


async def test_gaps_between_requests_use_configured_range(repo: Repository, tmp_path: Path) -> None:
    gateway = FakeGateway({"AAA-001": [("r1", Post("AAA-001"))]})
    await add_manual(repo, "AAA-001")
    cfg = ForumConfig(enabled=True, **LENIENT, request_gap_min_s=7, request_gap_max_s=9)
    executor, sleeps = make(repo, gateway, tmp_path, cfg)
    await executor.run()
    # 请求: 次数页 (不等) -> 搜索 -> 帖子页: 后两次各等一次, 取区间上限
    assert sleeps == [9, 9]
    low_gateway = FakeGateway({"AAA-002": [("r2", Post("AAA-002"))]})
    await add_manual(repo, "AAA-002")
    low, low_sleeps = make(repo, low_gateway, tmp_path, cfg, pick_low=True)
    await low.run(["AAA-002"])
    assert low_sleeps == [7, 7]


async def test_tracking_syncs_from_wanted_list_with_release_dates(repo: Repository, tmp_path: Path) -> None:
    async with repo._session() as session:
        session.add(JavlibraryWantedEntry(number="SSIS-961", video_code="v1"))
        session.add(JavlibraryWantedEntry(number="OLD-001", video_code="v2"))
        await session.commit()
    await repo.upsert_metadata("SSIS-961", release="2026-12-14")
    await repo.upsert_metadata("OLD-001", release="2026-01-01")
    executor, _ = make(repo, FakeGateway(), tmp_path)
    await executor.run()
    fresh = await repo.forum_tracking_get("SSIS-961")
    old = await repo.forum_tracking_get("OLD-001")
    assert fresh is not None and fresh.origin == ORIGIN_WANTED and fresh.release_date == date(2026, 12, 14)
    assert fresh.next_search_at == datetime(2026, 12, 21, tzinfo=BEIJING)
    assert old is not None and old.next_search_at is None and old.last_result == "expired"
    # 不再想要: 追踪项随之删除; 手动项保留
    async with repo._session() as session:
        await session.delete(await session.get(JavlibraryWantedEntry, "SSIS-961"))
        await session.commit()
    await add_manual(repo, "MAN-001")
    again, _ = make(repo, FakeGateway(), tmp_path)
    await again.run()
    assert await repo.forum_tracking_get("SSIS-961") is None
    assert await repo.forum_tracking_get("MAN-001") is not None


async def test_manual_numbers_are_searched_even_when_not_due(repo: Repository, tmp_path: Path) -> None:
    gateway = FakeGateway({"SSIS-961": [("r1", Post("SSIS-961"))]})
    executor, _ = make(repo, gateway, tmp_path)
    report = await executor.run(["ssis-961"])
    assert gateway.searches == ["SSIS-961"] and report.found_numbers == ["SSIS-961"]


async def test_disabled_midway_stops(repo: Repository, tmp_path: Path) -> None:
    gateway = FakeGateway()
    await add_manual(repo, "AAA-001")
    executor, _ = make(repo, gateway, tmp_path, is_enabled=lambda: False)
    report = await executor.run()
    assert report.stopped is StopReason.DISABLED and gateway.searches == []


async def test_nothing_due_does_not_touch_the_site(repo: Repository, tmp_path: Path) -> None:
    gateway = FakeGateway()
    executor, _ = make(repo, gateway, tmp_path)
    report = await executor.run()
    assert report.numbers_total == 0 and gateway.searches == []


def _zip_with_entry_bytes(corrupt: bytes) -> bytes:
    """一个只有 links.txt 的 zip, 把压缩数据开头换成 ``corrupt`` (条目头与中央目录保持有效)."""
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as archive:
        archive.writestr("links.txt", MAGNET * 20)
    data = bytearray(buffer.getvalue())
    offset = 30 + len("links.txt")
    data[offset : offset + len(corrupt)] = corrupt
    return bytes(data)


async def test_corrupt_archive_never_crashes_and_post_is_remembered(repo: Repository, tmp_path: Path) -> None:
    gateway = FakeGateway({"AAA-001": [("r1", Post("AAA-001", payload=_zip_with_entry_bytes(b"\xff\xff\xff\xff")))]})
    await add_manual(repo, "AAA-001")
    executor, _ = make(repo, gateway, tmp_path)
    report = await executor.run()
    assert report.stopped is None and report.downloaded == 1 and report.links == 0
    resource = await repo.forum_resource_get("r1")
    assert resource is not None and resource.downloaded_at is not None  # 不会每天重复下载并扣次数
    assert gateway.downloads == ["r1"]


async def test_unexpected_error_fails_only_that_number(
    repo: Repository, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    gateway = FakeGateway({"AAA-001": [("r1", Post("AAA-001"))], "AAA-002": [("r2", Post("AAA-002"))]})
    await add_manual(repo, "AAA-001", "AAA-002")
    original = repo.forum_link_facts

    async def boom(numbers: Any) -> Any:
        if "AAA-001" in numbers:
            raise RuntimeError("db exploded")
        return await original(numbers)

    monkeypatch.setattr(repo, "forum_link_facts", boom)
    executor, _ = make(repo, gateway, tmp_path)
    report = await executor.run()
    assert report.stopped is None and report.failures == {"unexpected_error": 1}
    assert report.found_numbers == ["AAA-002"]  # 下一个番号照常处理
    row = await repo.forum_tracking_get("AAA-001")
    assert row is not None and row.last_result == "failed" and row.next_search_at is not None


async def test_login_stop_is_not_swallowed_by_the_per_number_guard(repo: Repository, tmp_path: Path) -> None:
    gateway = FakeGateway(stop_on_search=StopReason.LOGIN_REQUIRED)
    await add_manual(repo, "AAA-001", "AAA-002")
    executor, _ = make(repo, gateway, tmp_path)
    report = await executor.run()
    assert report.stopped is StopReason.LOGIN_REQUIRED and gateway.searches == ["AAA-001"]


async def test_zero_daily_limit_does_not_search_at_all(repo: Repository, tmp_path: Path) -> None:
    gateway = FakeGateway({"AAA-001": [("r1", Post("AAA-001"))]})
    await add_manual(repo, "AAA-001")
    executor, _ = make(repo, gateway, tmp_path, ForumConfig(enabled=True, **LENIENT, daily_limit_per_board=0))
    report = await executor.run()
    assert report.skipped and gateway.searches == [] and report.numbers_total == 0
    row = await repo.forum_tracking_get("AAA-001")
    assert row is not None and row.last_searched_at is None and row.next_search_at == NOW


async def test_empty_wanted_list_does_not_delete_wanted_tracking(repo: Repository, tmp_path: Path) -> None:
    await repo.forum_tracking_save(
        [TrackingRow("OLD-001", ORIGIN_WANTED, None, NOW, NOW + timedelta(days=3), stop_after=NOW + timedelta(days=80))]
    )
    executor, _ = make(repo, FakeGateway(), tmp_path)
    await executor.run()  # 想要表是空的 (从没同步过, 或同步异常)
    assert await repo.forum_tracking_get("OLD-001") is not None


async def test_boards_in_one_pool_share_the_used_count(repo: Repository, tmp_path: Path) -> None:
    wallet = Wallet(
        {
            "b-a": BoardQuota("板塊甲", 55, 54, "pool1"),
            "b-b": BoardQuota("板塊乙", 55, 54, "pool1"),
        },
        NOW + timedelta(hours=6),
        54,
    )
    gateway = FakeGateway(
        {
            "AAA-001": [("r1", Post("AAA-001", board="b-a"))],
            "AAA-002": [("r2", Post("AAA-002", board="b-b"))],
        },
        wallet=wallet,
    )
    await add_manual(repo, "AAA-001", "AAA-002")
    executor, _ = make(repo, gateway, tmp_path)
    report = await executor.run()
    # 池里只剩 1 次: 第一个下载后, 另一个板块也已没有次数 (按池记, 不是各板块各记各的)
    assert gateway.downloads == ["r1"] and report.skipped_quota == 1
    assert {b.board_id: b.used for b in report.boards} == {"b-a": 55, "b-b": 55}


class _RejectingGateway(FakeGateway):
    """附件超限被拒收 (已点下载 / 没点下载) 的假站点."""

    def __init__(self, *args: object, charged: bool, **kwargs: object) -> None:
        super().__init__(*args, **kwargs)  # type: ignore[arg-type]
        self.charged = charged

    async def download(self, resource_id: str, dest_dir: Path, *, allow: Callable[[ResourcePage], bool]) -> Downloaded:
        self.downloads.append(resource_id)
        page = ResourcePage(BOARD, "板块", (Attachment("s1", "x.zip", "11 MB"),), None)
        return Downloaded(page, None, rejected="attachment_too_large", charged=self.charged)


@pytest.mark.parametrize("charged", [True, False])
async def test_rejected_attachment_is_terminal_and_not_redownloaded(
    repo: Repository, tmp_path: Path, charged: bool
) -> None:
    gateway = _RejectingGateway({"AAA-001": [("r1", Post("AAA-001"))]}, charged=charged)
    await add_manual(repo, "AAA-001")
    executor, _ = make(repo, gateway, tmp_path)
    report = await executor.run()
    assert report.failures == {"attachment_too_large": 1} and report.stopped is None
    resource = await repo.forum_resource_get("r1")
    assert resource is not None and resource.downloaded_at is not None
    assert resource.last_error == "attachment_too_large"
    assert report.boards[0].used == (1 if charged else 0)
    await add_manual(repo, "AAA-001")
    again, _ = make(repo, gateway, tmp_path)
    await again.run()
    assert gateway.downloads == ["r1"]  # 第二次不再下载 (不再扣次数)


async def test_paid_attachment_is_counted_not_an_error_and_terminal(repo: Repository, tmp_path: Path) -> None:
    class Paid(_RejectingGateway):
        async def download(
            self, resource_id: str, dest_dir: Path, *, allow: Callable[[ResourcePage], bool]
        ) -> Downloaded:
            self.downloads.append(resource_id)
            page = ResourcePage(BOARD, "板块", (Attachment("s1", "x.txt", "1 KB"),), None)
            return Downloaded(page, None, rejected="paid_attachment")

    gateway = Paid({"AAA-001": [("r1", Post("AAA-001"))]}, charged=False)
    await add_manual(repo, "AAA-001")
    executor, _ = make(repo, gateway, tmp_path)
    report = await executor.run()
    assert (report.skipped_paid, report.errors, report.failures) == (1, 0, {})
    resource = await repo.forum_resource_get("r1")
    assert resource is not None and resource.downloaded_at is not None and resource.last_error == "paid_attachment"
    assert report.boards[0].used == 0


class _NoWalletGateway(FakeGateway):
    async def fetch_wallet(self) -> Wallet:
        raise ItemFailed("wallet_unparsed")


async def test_unread_wallet_gives_unknown_limit_and_remaining(repo: Repository, tmp_path: Path) -> None:
    gateway = _NoWalletGateway({"AAA-001": [("r1", Post("AAA-001"))]})
    await add_manual(repo, "AAA-001")
    executor, _ = make(repo, gateway, tmp_path)
    report = await executor.run()
    assert report.failures == {"wallet_unparsed": 1}
    board = report.boards[0]
    assert (board.daily_limit, board.remaining, board.used) == (None, None, 1)
    from amane.handlers.forum_search import _result

    quota = _result(report).boards[0]
    assert quota.daily_limit is None and quota.remaining is None and quota.used == 1


async def test_torrent_attachment_becomes_magnet_link_and_file_is_kept(repo: Repository, tmp_path: Path) -> None:
    torrent = b"d4:infod6:lengthi1e4:name3:abce8:announce1:xe"
    gateway = FakeGateway({"AAA-001": [("r1", Post("AAA-001", payload=torrent, filename="AAA-001_CH.HD.torrent"))]})
    await add_manual(repo, "AAA-001")
    executor, _ = make(repo, gateway, tmp_path)
    report = await executor.run()
    assert (report.links, report.errors) == (1, 0)
    links = (await repo.forum_links_page(number="AAA-001", sources=None, limit=10, offset=0))[0]
    assert [row.source for row in links] == ["magnet"] and links[0].value.startswith("magnet:?xt=urn:btih:")
    assert links[0].value.endswith("&dn=abc")
    assert (tmp_path / "forum-downloads" / "AAA-001" / "r1" / "AAA-001_CH.HD.torrent").is_file()


async def test_unparsable_torrent_is_recorded_not_a_crash(repo: Repository, tmp_path: Path) -> None:
    gateway = FakeGateway({"AAA-001": [("r1", Post("AAA-001", payload=b"d4:info", filename="x.torrent"))]})
    await add_manual(repo, "AAA-001")
    executor, _ = make(repo, gateway, tmp_path)
    report = await executor.run()
    assert report.failures == {"torrent_unparsable": 1} and report.stopped is None
    resource = await repo.forum_resource_get("r1")
    assert resource is not None and resource.last_error == "torrent_unparsable" and resource.downloaded_at is not None


class _BodyGateway(FakeGateway):
    def __init__(self, *args: object, text: str, **kwargs: object) -> None:
        super().__init__(*args, **kwargs)  # type: ignore[arg-type]
        self.text = text

    async def download(self, resource_id: str, dest_dir: Path, *, allow: Callable[[ResourcePage], bool]) -> Downloaded:
        self.downloads.append(resource_id)
        return Downloaded(ResourcePage(BOARD, "板块", (), None), None, body_text=self.text)


async def test_body_links_are_ingested_without_using_quota(repo: Repository, tmp_path: Path) -> None:
    text = f"下載地址\n{MAGNET}\ned2k://|file|a.mp4|100|{'A' * 32}|/\n解壓密碼: pw1"
    gateway = _BodyGateway({"AAA-001": [("r1", Post("AAA-001"))]}, text=text)
    await add_manual(repo, "AAA-001")
    executor, _ = make(repo, gateway, tmp_path)
    report = await executor.run()
    assert (report.links, report.downloaded, report.errors) == (2, 0, 0)
    assert report.boards[0].used == 0  # 没点下载, 不占次数
    rows = (await repo.forum_links_page(number="AAA-001", sources=None, limit=10, offset=0))[0]
    assert sorted(r.source for r in rows) == ["ed2k_115_video", "magnet"] and {r.unzip_password for r in rows} == {
        "pw1"
    }
    resource = await repo.forum_resource_get("r1")
    assert resource is not None and resource.downloaded_at is not None and resource.download_file is None
    tracking = await repo.forum_tracking_get("AAA-001")
    assert tracking is not None and tracking.found


def zip_files(entries: dict[str, bytes]) -> bytes:
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        for name, data in entries.items():
            archive.writestr(name, data)
    return buffer.getvalue()


SRT = b"1\n00:00:01,000 --> 00:00:02,000\nhi\n"


async def test_subtitle_board_posts_are_downloaded_first(repo: Repository, tmp_path: Path) -> None:
    class Boards(FakeGateway):
        async def search(self, number: str) -> list[SearchHit]:
            self.searches.append(number)
            return [
                SearchHit("r1", BOARD, "高清有碼", "AAA-001 a"),
                SearchHit("r2", BOARD, "外挂字幕", "AAA-001 b"),
                SearchHit("r3", BOARD, "中文字幕有碼", "AAA-001 c"),  # 只含「字幕」的别的板块不提前
                SearchHit("r4", BOARD, "外掛字幕", "AAA-001 d"),
            ]

    gateway = Boards({"AAA-001": [(rid, Post("AAA-001")) for rid in ("r1", "r2", "r3", "r4")]})
    await add_manual(repo, "AAA-001")
    executor, _ = make(repo, gateway, tmp_path)
    await executor.run()
    assert gateway.downloads == ["r2", "r4", "r1", "r3"]


async def test_subtitle_files_are_stored_and_listed_as_links(repo: Repository, tmp_path: Path) -> None:
    payload = zip_files({"hhd800.com@aaa001.srt": SRT, "../evil.srt": SRT, "links.txt": MAGNET.encode()})
    gateway = FakeGateway({"AAA-001": [("r1", Post("AAA-001", payload=payload))]})
    await add_manual(repo, "AAA-001")
    executor, _ = make(repo, gateway, tmp_path)
    report = await executor.run()
    assert report.links == 2 and report.errors == 0
    rows = (await repo.forum_links_page(number="AAA-001", sources=["subtitle"], limit=10, offset=0))[0]
    assert [r.value for r in rows] == ["forum-downloads/AAA-001/r1/hhd800.com@aaa001.srt"]
    assert (tmp_path / rows[0].value).read_bytes() == SRT
    assert not (tmp_path / "forum-downloads" / "AAA-001" / "evil.srt").exists()
    assert await repo.forum_subtitle_resource_ids(["r1", "r2"]) == {"r1"}


async def test_backfill_reads_local_files_only_and_is_idempotent(repo: Repository, tmp_path: Path) -> None:
    from amane.forum.backfill import MARKER_NAME, backfill_local

    folder = tmp_path / "forum-downloads" / "AAA-001"
    (folder / "r1").mkdir(parents=True)
    (folder / "r2").mkdir(parents=True)
    (folder / "r1" / "a.torrent").write_bytes(b"d4:infod6:lengthi1e4:name3:abcee")
    (folder / "r2" / "b.zip").write_bytes(zip_files({"s.srt": SRT, "links.txt": MAGNET.encode()}))
    for rid, name, error in (("r1", "a.torrent", "archive_unsupported"), ("r2", "b.zip", None)):
        await repo.forum_resource_save(
            ResourceRow(
                rid,
                "AAA-001",
                BOARD,
                "板块",
                "t",
                downloaded_at=NOW,
                download_file=f"forum-downloads/AAA-001/{rid}/{name}",
                last_error=error,
            )
        )
    await repo.forum_resource_save(  # 下载文件指到 forum-downloads 之外: 不读
        ResourceRow("r3", "AAA-001", BOARD, "板块", "t", downloaded_at=NOW, download_file="../outside.zip")
    )
    first = await backfill_local(repo, tmp_path)
    assert first.resources == 2 and first.links == 3 and first.numbers == {"AAA-001"}
    sources = sorted(
        r.source for r in (await repo.forum_links_page(number="AAA-001", sources=None, limit=10, offset=0))[0]
    )
    assert sources == ["magnet", "magnet", "subtitle"]
    torrent_resource = await repo.forum_resource_get("r1")
    assert torrent_resource is not None and torrent_resource.last_error is None
    assert (folder / "r1" / MARKER_NAME).exists() and (folder / "r2" / "s.srt").read_bytes() == SRT
    again = await backfill_local(repo, tmp_path)
    assert again.resources == 0 and again.links == 0


async def test_run_backfills_before_anything_else_and_marks_found(repo: Repository, tmp_path: Path) -> None:
    folder = tmp_path / "forum-downloads" / "AAA-001" / "r1"
    folder.mkdir(parents=True)
    (folder / "a.torrent").write_bytes(b"d4:infod6:lengthi1e4:name3:abcee")
    await repo.forum_resource_save(
        ResourceRow(
            "r1",
            "AAA-001",
            BOARD,
            "板块",
            "t",
            downloaded_at=NOW,
            download_file="forum-downloads/AAA-001/r1/a.torrent",
            last_error="archive_unsupported",
        )
    )
    await add_manual(repo, "AAA-001")
    gateway = FakeGateway()
    executor, _ = make(repo, gateway, tmp_path, ForumConfig(enabled=True, **LENIENT, daily_limit_per_board=0))
    report = await executor.run()
    assert report.links == 1 and gateway.searches == []  # 没联网
    tracking = await repo.forum_tracking_get("AAA-001")
    assert tracking is not None and tracking.found


async def test_unknown_cost_is_retried_next_time_not_marked_downloaded(repo: Repository, tmp_path: Path) -> None:
    class Unknown(FakeGateway):
        async def download(
            self, resource_id: str, dest_dir: Path, *, allow: Callable[[ResourcePage], bool]
        ) -> Downloaded:
            self.downloads.append(resource_id)
            raise ItemFailed("quota_unknown")

    gateway = Unknown({"AAA-001": [("r1", Post("AAA-001"))]})
    await add_manual(repo, "AAA-001")
    executor, _ = make(repo, gateway, tmp_path)
    report = await executor.run()
    assert report.failures == {"quota_unknown": 1}
    resource = await repo.forum_resource_get("r1")
    assert resource is not None and resource.downloaded_at is None and resource.last_error == "quota_unknown"
    await add_manual(repo, "AAA-001")
    again, _ = make(repo, gateway, tmp_path)
    await again.run()
    assert gateway.downloads == ["r1", "r1"]  # 没写 downloaded_at: 下次搜索再处理


async def test_exhausted_board_skips_even_body_posts_without_opening_the_page(repo: Repository, tmp_path: Path) -> None:
    wallet = Wallet({BOARD: BoardQuota("高清有碼", 55, 55)}, NOW + timedelta(hours=6), 55)
    body = _BodyGateway({"AAA-001": [("r1", Post("AAA-001"))]}, text=MAGNET, wallet=wallet)
    await add_manual(repo, "AAA-001")
    executor, _ = make(repo, body, tmp_path)
    report = await executor.run()
    assert (report.links, report.skipped_quota, body.downloads) == (0, 1, [])  # 板块次数用完: 不打开页面, 推迟到明天
    row = await repo.forum_tracking_get("AAA-001")
    assert row is not None and row.last_result == "quota_skipped"


async def test_page_without_remaining_marks_the_pool_as_used_up(repo: Repository, tmp_path: Path) -> None:
    class ZeroLeft(FakeGateway):
        async def download(
            self, resource_id: str, dest_dir: Path, *, allow: Callable[[ResourcePage], bool]
        ) -> Downloaded:
            self.downloads.append(resource_id)
            page = ResourcePage(BOARD, "板块", (Attachment("s1", "x.zip", "1 KB"),), 0)
            return Downloaded(page, None)  # 没调 allow: 执行器自己要把次数池记成用满

    gateway = ZeroLeft({"AAA-001": [("r1", Post("AAA-001"))], "AAA-002": [("r2", Post("AAA-002"))]})
    await add_manual(repo, "AAA-001", "AAA-002")
    executor, _ = make(repo, gateway, tmp_path)
    report = await executor.run()
    assert gateway.downloads == ["r1"]  # 第二个番号没打开页面
    assert report.skipped_quota == 2


async def test_candidates_all_quota_unknown_retry_weekly(repo: Repository, tmp_path: Path) -> None:
    class Unknown(FakeGateway):
        async def download(
            self, resource_id: str, dest_dir: Path, *, allow: Callable[[ResourcePage], bool]
        ) -> Downloaded:
            raise ItemFailed("quota_unknown")

    await add_manual(repo, "AAA-001")
    executor, _ = make(repo, Unknown({"AAA-001": [("r1", Post("AAA-001")), ("r2", Post("AAA-001 v2"))]}), tmp_path)
    await executor.run()
    row = await repo.forum_tracking_get("AAA-001")
    assert row is not None and row.next_search_at == datetime(2026, 12, 23, 0, 0, tzinfo=BEIJING)


async def test_mixed_failures_still_retry_tomorrow(repo: Repository, tmp_path: Path) -> None:
    class Mixed(FakeGateway):
        async def download(
            self, resource_id: str, dest_dir: Path, *, allow: Callable[[ResourcePage], bool]
        ) -> Downloaded:
            raise ItemFailed("quota_unknown" if resource_id == "r1" else "download_failed")

    await add_manual(repo, "AAA-001")
    executor, _ = make(repo, Mixed({"AAA-001": [("r1", Post("AAA-001")), ("r2", Post("AAA-001 v2"))]}), tmp_path)
    await executor.run()
    row = await repo.forum_tracking_get("AAA-001")
    assert row is not None and row.next_search_at is not None and row.next_search_at < NOW + timedelta(days=7)


async def test_no_permission_is_not_terminal_not_a_failure_and_retries_weekly(repo: Repository, tmp_path: Path) -> None:
    class Denied(FakeGateway):
        async def download(
            self, resource_id: str, dest_dir: Path, *, allow: Callable[[ResourcePage], bool]
        ) -> Downloaded:
            self.downloads.append(resource_id)
            page = ResourcePage(BOARD, "板块", (Attachment("s1", "x.zip", "1 KB", no_permission=True),), 5)
            return Downloaded(page, None, rejected="no_permission")

    numbers = [f"AAA-{i:03d}" for i in range(1, MAX_CONSECUTIVE_FAILURES + 3)]
    gateway = Denied({n: [(f"r{n}", Post(n))] for n in numbers})
    await add_manual(repo, *numbers)
    executor, _ = make(repo, gateway, tmp_path)
    report = await executor.run()
    assert report.stopped is None and len(gateway.downloads) == len(numbers)
    assert (report.skipped_no_permission, report.skipped_paid, report.errors) == (len(numbers), 0, 0)
    resource = await repo.forum_resource_get(f"r{numbers[0]}")
    assert resource is not None and resource.downloaded_at is None and resource.last_error == "no_permission"
    row = await repo.forum_tracking_get(numbers[0])
    assert row is not None and row.last_result == "no_links"
    assert row.next_search_at == datetime(2026, 12, 23, 0, 0, tzinfo=BEIJING)


class _PaidGateway(FakeGateway):
    async def download(self, resource_id: str, dest_dir: Path, *, allow: Callable[[ResourcePage], bool]) -> Downloaded:
        self.downloads.append(resource_id)
        page = ResourcePage(BOARD, "板块", (Attachment("s1", "x.zip", "1 KB", paid_evidence=True),), 5)
        return Downloaded(page, None, rejected="paid_attachment")


async def test_paid_verdict_is_terminal_when_the_wallet_was_read(repo: Repository, tmp_path: Path) -> None:
    await add_manual(repo, "AAA-001")
    executor, _ = make(repo, _PaidGateway({"AAA-001": [("r1", Post("AAA-001"))]}), tmp_path)
    report = await executor.run()
    assert report.skipped_paid == 1
    resource = await repo.forum_resource_get("r1")
    assert resource is not None and resource.downloaded_at is not None and resource.last_error == "paid_attachment"


async def test_paid_verdict_is_downgraded_to_unknown_when_the_wallet_failed(repo: Repository, tmp_path: Path) -> None:
    class NoWallet(_PaidGateway):
        async def fetch_wallet(self) -> Wallet:
            raise ItemFailed("wallet_unparsed")

    await add_manual(repo, "AAA-001")
    executor, _ = make(repo, NoWallet({"AAA-001": [("r1", Post("AAA-001"))]}), tmp_path)
    report = await executor.run()
    assert report.skipped_paid == 0 and report.failures.get("quota_unknown") == 1
    resource = await repo.forum_resource_get("r1")
    assert resource is not None and resource.downloaded_at is None and resource.last_error == "quota_unknown"


async def test_marker_write_failure_does_not_fail_the_ingest(
    repo: Repository, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    original = Path.write_text

    def boom(self: Path, *args: object, **kwargs: object) -> int:
        if self.name.startswith(".reprocessed"):
            raise PermissionError("denied")
        return original(self, *args, **kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr(Path, "write_text", boom)
    gateway = FakeGateway({"AAA-001": [("r1", Post("AAA-001"))]})
    await add_manual(repo, "AAA-001")
    executor, _ = make(repo, gateway, tmp_path)
    report = await executor.run()
    assert (report.links, report.errors) == (1, 0)
    resource = await repo.forum_resource_get("r1")
    assert resource is not None and resource.downloaded_at is not None and resource.last_error is None


async def test_ingest_writes_the_reprocessed_marker_only_on_success(repo: Repository, tmp_path: Path) -> None:
    from amane.forum.backfill import MARKER_NAME

    good = FakeGateway({"AAA-001": [("r1", Post("AAA-001"))]})
    bad = FakeGateway({"BBB-002": [("r2", Post("BBB-002", payload=b"d4:info", filename="x.torrent"))]})
    await add_manual(repo, "AAA-001", "BBB-002")
    for gateway in (good, bad):
        executor, _ = make(repo, gateway, tmp_path)
        await executor.run()
    assert (tmp_path / "forum-downloads" / "AAA-001" / "r1" / MARKER_NAME).exists()
    assert not (tmp_path / "forum-downloads" / "BBB-002" / "r2" / MARKER_NAME).exists()


async def test_backfill_keeps_last_searched_at(repo: Repository, tmp_path: Path) -> None:
    folder = tmp_path / "forum-downloads" / "AAA-001" / "r1"
    folder.mkdir(parents=True)
    (folder / "a.torrent").write_bytes(b"d4:infod6:lengthi1e4:name3:abcee")
    await repo.forum_resource_save(
        ResourceRow(
            "r1",
            "AAA-001",
            BOARD,
            "板块",
            "t",
            downloaded_at=NOW,
            download_file="forum-downloads/AAA-001/r1/a.torrent",
            last_error="archive_unsupported",
        )
    )
    searched = NOW - timedelta(days=3)
    await repo.forum_tracking_save(
        [TrackingRow("AAA-001", ORIGIN_MANUAL, None, NOW, NOW, searched, NOW + timedelta(days=90))]
    )
    executor, _ = make(repo, FakeGateway(), tmp_path, ForumConfig(enabled=True, **LENIENT, daily_limit_per_board=0))
    await executor.run()
    row = await repo.forum_tracking_get("AAA-001")
    assert row is not None and row.found and row.last_searched_at == searched


# ---- 停止条件 (默认 1080P + 中文字幕, 可改) ----


async def _first_result(repo: Repository, tmp_path: Path, cfg: ForumConfig, title: str) -> TrackingRow:
    gateway = FakeGateway({"SSIS-961": [("r1", Post(title))]})
    await add_manual(repo, "SSIS-961")
    executor, _ = make(repo, gateway, tmp_path, cfg)
    await executor.run()
    row = await repo.forum_tracking_get("SSIS-961")
    assert row is not None
    return row


async def test_stop_min_quality_decides_whether_a_found_post_stops_tracking(repo: Repository, tmp_path: Path) -> None:
    strict = ForumConfig(enabled=True, stop_min_quality=ForumQuality.Q1080P, stop_require_subtitle=False)
    lenient = ForumConfig(enabled=True, stop_min_quality=ForumQuality.Q720P, stop_require_subtitle=False)

    below = await _first_result(repo, tmp_path, strict, "[SSIS-961] 720P")
    assert not below.found and below.last_result == "below_target" and below.next_search_at is not None

    enough = await _first_result(repo, tmp_path / "b", lenient, "[SSIS-961] 720P")
    assert enough.found and enough.last_result == "found" and enough.next_search_at is None


async def test_stop_require_subtitle_decides_whether_a_found_post_stops_tracking(
    repo: Repository, tmp_path: Path
) -> None:
    need = ForumConfig(enabled=True, stop_min_quality=ForumQuality.Q1080P, stop_require_subtitle=True)
    skip = ForumConfig(enabled=True, stop_min_quality=ForumQuality.Q1080P, stop_require_subtitle=False)

    keep_going = await _first_result(repo, tmp_path, need, "[SSIS-961] 1080P")
    assert not keep_going.found and keep_going.last_result == "below_target"

    stop = await _first_result(repo, tmp_path / "b", skip, "[SSIS-961] 1080P")
    assert stop.found


async def test_found_posts_keep_their_links_even_when_below_target(repo: Repository, tmp_path: Path) -> None:
    await _first_result(repo, tmp_path, ForumConfig(enabled=True), "[SSIS-961] 720P")

    _, total = await repo.forum_links_page(number=None, sources=None, limit=10, offset=0)

    assert total == 1  # 链接照存, 只是继续追更好的版本


async def test_save_tracking_does_not_rewrite_origin_or_resurrect_a_deleted_row(
    repo: Repository, tmp_path: Path
) -> None:
    """任务期间用户取消了下载 (追踪项被删): 论坛任务收尾只更新排期字段, 不把行建回来."""
    gateway = FakeGateway({"SSIS-961": [("r1", Post("[SSIS-961] 1080P 中文字幕"))]})
    await add_manual(repo, "SSIS-961")
    executor, _ = make(repo, gateway, tmp_path, ForumConfig(enabled=True, **LENIENT))
    original = repo.forum_tracking_update

    async def deleting(number: str, *args: Any, **kw: Any) -> Any:
        await repo.forum_tracking_delete([number])
        return await original(number, *args, **kw)

    repo.forum_tracking_update = deleting  # type: ignore[method-assign]
    await executor.run()

    assert await repo.forum_tracking_get("SSIS-961") is None
