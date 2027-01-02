"""加入下载的服务层: 加入 / 拒绝 / 重下 / 取消 (三种 JavLibrary 情形) / 交给论坛 / 重新搜索 / 入库对账 / 停止条件对账. 真实片库 (SQLite), 不联网."""

from datetime import UTC, datetime, timedelta

import pytest
from structlog.testing import capture_logs

from amane.config import ForumConfig
from amane.db.discard import DiscardRecord
from amane.db.repos import DownloadRow, LinkRow, ResourceRow, TrackingRow
from amane.db.repository import Repository
from amane.downloads.briefs import build_briefs
from amane.downloads.service import (
    ADDED,
    ALREADY,
    IN_LIBRARY,
    MODE_LISTED,
    MODE_SCHEDULED,
    DownloadService,
    jl_state_on_add,
    jl_state_on_release,
)
from amane.forum.plan import ORIGIN_DOWNLOAD, ORIGIN_MANUAL, ORIGIN_WANTED

pytestmark = pytest.mark.asyncio(loop_scope="function")

NOW = datetime(2026, 12, 20, 12, 0, tzinfo=UTC)


def service(repo: Repository, cfg: ForumConfig | None = None) -> DownloadService:
    config = cfg or ForumConfig(enabled=True)
    return DownloadService(repo, lambda: config, now=lambda: NOW)


async def add_video(repo: Repository, number: str, *, height: int | None = 1080, subtitle: bool = True) -> int:
    meta = await repo.upsert_metadata(number, raw={})
    assert meta.id is not None
    await repo.create_media_file(
        1, path=f"/lib/{number}.mp4", number=number, metadata_id=meta.id, video_height=height, chinese_subtitle=subtitle
    )
    return meta.id


async def discard(repo: Repository, metadata_id: int) -> None:
    assert await repo.apply_metadata_discard(metadata_id, DiscardRecord(reasons=["x"], archives=[]), []) is not None


async def add_link(repo: Repository, number: str, source: str, title: str, rid: str = "r1") -> None:
    await repo.forum_resource_save(ResourceRow(rid, number, "b", "板块", title, downloaded_at=NOW))
    await repo.forum_links_add([LinkRow(number, rid, source, f"{source}:{rid}")])


async def test_add_puts_the_film_in_the_list_without_touching_the_forum(repo: Repository) -> None:
    result = await service(repo).add(["abc-001", "ABC-001"])

    assert [(r.number, r.result) for r in result] == [("ABC-001", ADDED)]
    row = await repo.download_get("ABC-001")
    assert row is not None
    assert (row.status, row.kind, row.search_mode, row.jl_state) == ("active", "download", MODE_LISTED, "pending_add")
    assert await repo.forum_tracking_get("ABC-001") is None  # 加入只进列表, 不触发搜索


async def test_adding_twice_reports_already_and_keeps_one_row(repo: Repository) -> None:
    await service(repo).add(["ABC-001"])

    result = await service(repo).add(["ABC-001"])

    assert result[0].result == ALREADY
    assert len(await repo.download_list()) == 1


async def test_film_with_a_video_in_the_library_is_rejected(repo: Repository) -> None:
    await add_video(repo, "ABC-001")

    result = await service(repo).add(["ABC-001"])

    assert result[0].result == IN_LIBRARY
    assert await repo.download_get("ABC-001") is None


async def test_metadata_only_film_can_be_added(repo: Repository) -> None:
    meta = await repo.upsert_metadata("ABC-002", raw={})

    result = await service(repo).add(["ABC-002"])

    assert result[0].result == ADDED
    row = await repo.download_get("ABC-002")
    assert row is not None and row.kind == "download" and row.metadata_id == meta.id


async def test_discarded_film_is_added_as_redownload(repo: Repository) -> None:
    meta = await repo.upsert_metadata("ABC-003", raw={})
    assert meta.id is not None
    await discard(repo, meta.id)

    await service(repo).add(["ABC-003"])

    row = await repo.download_get("ABC-003")
    assert row is not None and row.kind == "redownload"


@pytest.mark.parametrize(
    ("previous", "expected"),
    [
        ("none", "pending_add"),
        ("removed", "pending_add"),
        ("failed", "pending_add"),
        ("not_on_site", "pending_add"),
        ("pending_remove", "added"),  # 站上仍是我们写的想要: 回到已写入, 不必先撤再写
        ("writing", "writing"),
        ("preexisting", "preexisting"),
        ("added", "added"),
    ],
)
async def test_readding_after_cancel_picks_the_right_jl_edge(previous: str, expected: str) -> None:
    assert jl_state_on_add(previous) == expected


@pytest.mark.parametrize(
    ("previous", "library", "expected"),
    [
        ("pending_add", False, "none"),  # 没写过直接作废
        ("added", False, "pending_remove"),
        ("preexisting", False, "preexisting"),  # 取消只撤我们加的
        ("preexisting", True, "pending_remove"),  # 入库后撤想要 (用户 12-18), 不论是不是原本标的
        ("writing", False, "writing"),
        ("added", True, "pending_remove"),
        ("failed", False, "none"),
        ("not_on_site", True, "none"),
    ],
)
async def test_release_jl_edges(previous: str, library: bool, expected: str) -> None:
    assert jl_state_on_release(previous, library=library) == expected


async def test_cancel_with_nothing_written_drops_the_jl_work(repo: Repository) -> None:
    await service(repo).add(["ABC-001"])

    result = await service(repo).cancel(["ABC-001"])

    assert result[0].result == "canceled"
    row = await repo.download_get("ABC-001")
    assert row is not None and (row.status, row.jl_state) == ("canceled", "none")


async def test_cancel_after_we_wrote_the_want_queues_a_removal(repo: Repository) -> None:
    await service(repo).add(["ABC-001"])
    await repo.download_update("ABC-001", NOW, jl_state="added")

    await service(repo).cancel(["ABC-001"])

    row = await repo.download_get("ABC-001")
    assert row is not None and row.jl_state == "pending_remove"


async def test_cancel_a_preexisting_want_leaves_it_alone(repo: Repository) -> None:
    await service(repo).add(["ABC-001"])
    await repo.download_update("ABC-001", NOW, jl_state="preexisting")

    await service(repo).cancel(["ABC-001"])

    row = await repo.download_get("ABC-001")
    assert row is not None and row.jl_state == "preexisting"


async def test_cancel_unknown_number_is_not_active(repo: Repository) -> None:
    assert (await service(repo).cancel(["ZZZ-999"]))[0].result == "not_active"


async def test_schedule_takes_over_the_forum_tracking_and_cancel_deletes_it(repo: Repository) -> None:
    await service(repo).add(["ABC-001"])

    result = await service(repo).schedule(["ABC-001"])

    assert result[0].result == MODE_SCHEDULED
    tracking = await repo.forum_tracking_get("ABC-001")
    assert tracking is not None and tracking.origin == ORIGIN_DOWNLOAD and tracking.next_search_at == NOW
    row = await repo.download_get("ABC-001")
    assert row is not None and row.search_mode == MODE_SCHEDULED and row.prev_origin is None

    await service(repo).cancel(["ABC-001"])

    assert await repo.forum_tracking_get("ABC-001") is None


@pytest.mark.parametrize("origin", [ORIGIN_WANTED, ORIGIN_MANUAL])
async def test_cancel_restores_a_pre_existing_tracking_origin_and_keeps_links(repo: Repository, origin: str) -> None:
    await repo.forum_tracking_save(
        [TrackingRow("ABC-001", origin, None, NOW, NOW, stop_after=NOW + timedelta(days=30))]
    )
    await add_link(repo, "ABC-001", "magnet", "ABC-001 720P")
    await service(repo).add(["ABC-001"])
    await service(repo).schedule(["ABC-001"])
    assert (await repo.forum_tracking_get("ABC-001")).origin == ORIGIN_DOWNLOAD  # type: ignore[union-attr]

    await service(repo).cancel(["ABC-001"])

    restored = await repo.forum_tracking_get("ABC-001")
    assert restored is not None and restored.origin == origin
    assert await repo.forum_number_has_links("ABC-001")  # 链接留在清单


async def test_research_puts_it_back_in_the_list_and_resets_a_failed_jl(repo: Repository) -> None:
    await service(repo).add(["ABC-001"])
    await service(repo).schedule(["ABC-001"])
    await repo.download_update("ABC-001", NOW, jl_state="failed", jl_attempts=5, jl_error="http_500")

    with capture_logs() as logs:
        result = await service(repo).research(["ABC-001"])

    [line] = [r for r in logs if r["event"] == "download research requested"]
    assert (line["previous_jl_state"], line["previous_jl_attempts"], line["jl_reset"]) == ("failed", 5, True)
    assert result[0].result == MODE_LISTED
    assert await repo.forum_tracking_get("ABC-001") is None
    row = await repo.download_get("ABC-001")
    assert row is not None
    assert (row.search_mode, row.jl_state, row.jl_attempts, row.jl_error) == (MODE_LISTED, "pending_add", 0, None)


async def test_reconcile_finishes_requests_whose_video_arrived(repo: Repository) -> None:
    await service(repo).add(["ABC-001", "ABC-002"])
    await repo.download_update("ABC-001", NOW, jl_state="added")
    await service(repo).schedule(["ABC-001"])
    await add_video(repo, "ABC-001", height=720, subtitle=False)

    report = await service(repo).reconcile()

    assert report.done == 1
    done = await repo.download_get("ABC-001")
    assert done is not None and (done.status, done.jl_state) == ("done", "pending_remove")  # 入库后撤想要
    assert done.done_at == NOW
    assert await repo.forum_tracking_get("ABC-001") is None
    other = await repo.download_get("ABC-002")
    assert other is not None and other.status == "active"


async def test_redownload_done_keeps_the_discarded_flag_for_the_user_to_clear(repo: Repository) -> None:
    meta_id = await add_video(repo, "ABC-004")
    await repo.download_save(DownloadRow(number="ABC-004", kind="redownload"), NOW)
    await discard(repo, meta_id)  # 弃置后文件行被移走; 这里文件行还在, 模拟「新视频到手」

    await service(repo).reconcile()

    row = await repo.download_get("ABC-004")
    assert row is not None and row.status == "done"
    briefs, library = await build_briefs(repo, ["ABC-004"], ForumConfig(), now=NOW)
    assert library["ABC-004"].discarded and library["ABC-004"].has_video  # 不自动清弃置: 由用户点「清除弃置标记」
    assert briefs["ABC-004"].kind == "redownload" and briefs["ABC-004"].status == "done"


async def test_reconcile_stops_tracking_when_library_video_meets_target(repo: Repository) -> None:
    await repo.forum_tracking_save(
        [TrackingRow("ABC-001", ORIGIN_MANUAL, None, NOW, NOW, stop_after=NOW + timedelta(days=30))]
    )
    await add_video(repo, "ABC-001", height=2160, subtitle=True)

    report = await service(repo).reconcile()

    assert report.stopped_by_library == 1
    row = await repo.forum_tracking_get("ABC-001")
    assert row is not None and row.found and row.next_search_at is None and row.last_result == "in_library"


async def test_reconcile_keeps_chasing_when_library_video_is_below_target(repo: Repository) -> None:
    await repo.forum_tracking_save(
        [TrackingRow("ABC-001", ORIGIN_MANUAL, None, NOW, NOW, stop_after=NOW + timedelta(days=30))]
    )
    await add_video(repo, "ABC-001", height=720, subtitle=True)

    await service(repo).reconcile()

    row = await repo.forum_tracking_get("ABC-001")
    assert row is not None and not row.found and row.next_search_at == NOW  # 升级用: 继续追


async def test_reconcile_reopens_old_found_rows_that_miss_the_target_inside_the_window(repo: Repository) -> None:
    """以前「找到任何链接就停」留下的存量: 画质不够 / 没字幕、窗口没到期的重开继续每周搜; 窗口已过期的不动."""
    soon = NOW + timedelta(days=30)
    await repo.forum_tracking_save(
        [
            TrackingRow("ABC-001", ORIGIN_MANUAL, None, NOW, None, stop_after=soon, found=True, last_result="found"),
            TrackingRow(
                "ABC-002",
                ORIGIN_MANUAL,
                None,
                NOW,
                None,
                stop_after=NOW - timedelta(days=1),
                found=True,
                last_result="found",
            ),
            TrackingRow("ABC-003", ORIGIN_MANUAL, None, NOW, None, stop_after=soon, found=True, last_result="found"),
        ]
    )
    await add_link(repo, "ABC-001", "magnet", "ABC-001 720P", "r1")
    await add_link(repo, "ABC-002", "magnet", "ABC-002 720P", "r2")
    await add_link(repo, "ABC-003", "magnet", "ABC-003 1080P 中文字幕", "r3")

    report = await service(repo).reconcile()

    assert report.reopened == 1
    reopened = await repo.forum_tracking_get("ABC-001")
    assert reopened is not None and not reopened.found and reopened.last_result == "below_target"
    assert reopened.next_search_at is not None and reopened.next_search_at > NOW
    for number in ("ABC-002", "ABC-003"):
        row = await repo.forum_tracking_get(number)
        assert row is not None and row.found


async def test_brief_states_pending_has_links_not_found(repo: Repository) -> None:
    cfg = ForumConfig(enabled=True)
    await service(repo).add(["ABC-001", "ABC-002", "ABC-003"])
    await service(repo).schedule(["ABC-002", "ABC-003"])
    await add_link(repo, "ABC-002", "magnet", "ABC-002 1080P")
    await add_link(repo, "ABC-001", "subtitle", "ABC-001 外挂字幕", "rs")  # 只有字幕文件: 还没找到视频
    await repo.forum_tracking_update("ABC-003", next_search_at=None, last_searched_at=NOW, last_result="no_candidates")

    briefs, _ = await build_briefs(repo, ["ABC-001", "ABC-002", "ABC-003"], cfg, now=NOW)

    assert (briefs["ABC-001"].state, briefs["ABC-001"].phase) == ("pending", "listed")
    assert briefs["ABC-001"].link_count == 0 and briefs["ABC-001"].has_subtitle_file
    assert (briefs["ABC-002"].state, briefs["ABC-002"].link_count, briefs["ABC-002"].best_quality) == (
        "has_links",
        1,
        "1080p",
    )
    assert (briefs["ABC-003"].state, briefs["ABC-003"].phase) == ("not_found", "finished")


async def test_brief_counts_a_link_repeated_across_posts_once(repo: Repository) -> None:
    await service(repo).add(["ABC-001"])
    for rid in ("r1", "r2"):
        await repo.forum_resource_save(ResourceRow(rid, "ABC-001", "b", "板块", "ABC-001", downloaded_at=NOW))
    same = "ed2k://|file|a.mp4|5|" + "A" * 32 + "|/"
    await repo.forum_links_add(
        [
            LinkRow("ABC-001", "r1", "ed2k_115_video", same),
            LinkRow("ABC-001", "r2", "ed2k_115_video", same.replace("|/", "|h=ZZZ|/")),
            LinkRow("ABC-001", "r1", "magnet", "magnet:?xt=urn:btih:" + "c" * 40),
            LinkRow("ABC-001", "r2", "magnet", "magnet:?xt=urn:btih:" + "C" * 40),
            LinkRow("ABC-001", "r2", "fichier", "https://1fichier.com/?abc"),
        ]
    )

    briefs, _ = await build_briefs(repo, ["ABC-001"], ForumConfig(enabled=True), now=NOW)

    assert briefs["ABC-001"].link_count == 3


# --- Q355 (G07-09): 读到行之后、保存之前 WANT 改了状态, 不能按旧值整行写回 ---


def _settle_after_read(repo: Repository, monkeypatch: pytest.MonkeyPatch, method: str, state: str) -> None:
    original = getattr(repo, method)
    armed = True

    async def read(*args: object) -> object:
        nonlocal armed
        found = await original(*args)
        if armed:
            armed = False
            await repo.download_update("ABC-001", datetime.now(UTC), jl_state=state, jl_intent=None)
        return found

    monkeypatch.setattr(repo, method, read)


async def test_readd_does_not_write_back_a_stale_jl_state(repo: Repository, monkeypatch: pytest.MonkeyPatch) -> None:
    await repo.download_save(
        DownloadRow(number="ABC-001", status="canceled", jl_state="writing", jl_intent="add_sent"), datetime.now(UTC)
    )
    _settle_after_read(repo, monkeypatch, "download_get_many", "added")

    await service(repo).add(["ABC-001"])

    row = await repo.download_get("ABC-001")
    assert row is not None and (row.status, row.jl_state, row.jl_intent) == ("active", "added", None)


async def test_cancel_does_not_write_back_a_stale_jl_state(repo: Repository, monkeypatch: pytest.MonkeyPatch) -> None:
    await repo.download_save(
        DownloadRow(number="ABC-001", status="active", jl_state="writing", jl_intent="add"), datetime.now(UTC)
    )
    _settle_after_read(repo, monkeypatch, "download_get", "added")

    await service(repo).cancel(["ABC-001"])

    row = await repo.download_get("ABC-001")
    assert row is not None and (row.status, row.jl_state) == ("canceled", "pending_remove")
