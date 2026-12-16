"""排期与链接筛选 (纯函数)."""

from __future__ import annotations

from datetime import UTC, date, datetime, timedelta

import pytest

from amane.enums import ForumSource
from amane.forum.codes import safe_dir_name, safe_filename, title_matches_number
from amane.forum.plan import (
    BEIJING,
    ORIGIN_MANUAL,
    ORIGIN_WANTED,
    initial_schedule,
    next_after_search,
    next_reset_after,
    select_links,
)

NOW = datetime(2026, 12, 16, 12, 0, tzinfo=UTC)
RELEASE = date(2026, 12, 1)
RELEASE_AT = datetime(2026, 12, 1, tzinfo=BEIJING)  # 发售日按北京时间日界算


def test_known_release_first_search_a_week_later_until_90_days() -> None:
    schedule = initial_schedule(ORIGIN_WANTED, RELEASE, NOW)
    assert schedule.next_search_at == RELEASE_AT + timedelta(days=7)
    assert schedule.stop_after == RELEASE_AT + timedelta(days=90)


def test_release_boundaries_are_beijing_midnights_in_utc() -> None:
    schedule = initial_schedule(ORIGIN_WANTED, RELEASE, NOW)
    assert schedule.next_search_at == datetime(2026, 12, 8, 0, 0, tzinfo=BEIJING)
    assert schedule.next_search_at == datetime(2026, 12, 7, 16, 0, tzinfo=UTC)  # 北京 0 点 = 前一天 UTC 16:00
    assert schedule.stop_after == datetime(2027, 3, 1, 0, 0, tzinfo=BEIJING)
    # 搜索当天的 0:10 入队时已到期, 与每周节奏 (日界对齐) 一致
    assert schedule.next_search_at is not None
    assert schedule.next_search_at <= datetime(2026, 12, 8, 0, 10, tzinfo=BEIJING)


def test_future_release_waits_for_release_plus_seven() -> None:
    schedule = initial_schedule(ORIGIN_WANTED, date(2027, 1, 10), NOW)
    assert schedule.next_search_at == datetime(2027, 1, 17, tzinfo=BEIJING)


def test_release_window_already_over_means_no_search() -> None:
    schedule = initial_schedule(ORIGIN_WANTED, date(2026, 6, 1), NOW)
    assert schedule.next_search_at is None
    assert schedule.stop_after == datetime(2026, 6, 1, tzinfo=BEIJING) + timedelta(days=90)


def test_unknown_release_searches_now_and_window_starts_at_join() -> None:
    schedule = initial_schedule(ORIGIN_WANTED, None, NOW)
    assert (schedule.next_search_at, schedule.stop_after) == (NOW, NOW + timedelta(days=90))


def test_manual_item_ignores_release_date() -> None:
    schedule = initial_schedule(ORIGIN_MANUAL, date(2020, 1, 1), NOW)
    assert (schedule.next_search_at, schedule.stop_after) == (NOW, NOW + timedelta(days=90))


def test_after_search_weekly_retry_and_found_stops() -> None:
    stop = NOW + timedelta(days=90)
    assert next_after_search(NOW, stop, found=False, quota_skipped=False) == datetime(
        2026, 12, 23, 0, 0, tzinfo=BEIJING
    )
    assert next_after_search(NOW, stop, found=True, quota_skipped=False) is None
    assert next_after_search(stop, stop, found=False, quota_skipped=False) is None
    assert next_after_search(stop + timedelta(days=1), stop, found=False, quota_skipped=True) is None


def test_weekly_retry_is_aligned_to_the_beijing_day_boundary_so_the_daily_slot_is_not_missed() -> None:
    # 定时任务北京时间 0:10 入队, 执行时刻 0:10:30; 直接 +7 天会落在下一周 0:10:30, 晚于那天的 0:10 入队, 要等到第 8 天
    now = datetime(2026, 12, 16, 0, 10, 30, tzinfo=BEIJING)
    nxt = next_after_search(now, None, found=False, quota_skipped=False)
    assert nxt == datetime(2026, 12, 23, 0, 0, tzinfo=BEIJING)
    assert nxt is not None
    assert nxt <= datetime(2026, 12, 23, 0, 10, tzinfo=BEIJING)  # 下周同一天的 0:10 入队时已到期
    stop = now + timedelta(days=3)
    assert next_after_search(now, stop, found=False, quota_skipped=False) == stop  # 仍受截止约束


def test_after_search_last_search_on_deadline_day() -> None:
    stop = NOW + timedelta(days=3)
    assert next_after_search(NOW, stop, found=False, quota_skipped=False) == stop


def test_quota_skipped_retries_after_beijing_midnight() -> None:
    now = datetime(2026, 12, 16, 3, 0, tzinfo=UTC)  # 北京时间 12-16 11:00
    expected = datetime(2026, 12, 17, 0, 0, tzinfo=BEIJING)
    assert next_after_search(now, None, found=False, quota_skipped=True) == expected
    assert next_reset_after(datetime(2026, 12, 16, 16, 30, tzinfo=UTC)) == datetime(2026, 12, 18, 0, 0, tzinfo=BEIJING)


@pytest.mark.parametrize(
    ("first_only", "only", "expected"),
    [
        (False, None, ["magnet", "ed2k_115_video", "baidu_link"]),
        (True, None, ["magnet"]),
        (True, {"ed2k_115_video", "baidu_link"}, ["ed2k_115_video"]),
        (False, {"baidu_link"}, ["baidu_link"]),
        (True, {"fichier"}, []),
        (False, set(), ["magnet", "ed2k_115_video", "baidu_link"]),
    ],
)
def test_select_links_priority_filter_first_only(first_only: bool, only: set[str] | None, expected: list[str]) -> None:
    priority = [ForumSource.MAGNET, ForumSource.ED2K_115_VIDEO, ForumSource.BAIDU_LINK]
    links = ["baidu_link", "ed2k_115_video", "magnet"]
    assert select_links(links, str, priority, only=only, first_only=first_only) == expected


def test_select_links_keeps_all_links_of_the_first_source_and_unlisted_sources_last() -> None:
    priority = [ForumSource.MAGNET]
    assert select_links(["fichier", "magnet", "magnet"], str, priority) == ["magnet", "magnet", "fichier"]
    assert select_links(["fichier", "magnet", "magnet"], str, priority, first_only=True) == ["magnet", "magnet"]
    assert select_links([], str, priority, first_only=True) == []


@pytest.mark.parametrize(
    ("title", "number", "expected"),
    [
        ("[SSIS-961] 標題", "SSIS-961", True),
        ("ssis00961 xxx", "SSIS-961", True),
        ("SSIS961", "SSIS-961", True),
        ("SSIS-9610", "SSIS-961", False),
        ("SSIS-96", "SSIS-961", False),
        ("SSIS-961", "SSIS-96", False),
        ("SSIS-961 [HD]", "SSIS-96", False),
        ("ABP-961", "SSIS-961", False),
        ("", "SSIS-961", False),
        ("SSIS-961", " ", False),
    ],
)
def test_title_matches_number(title: str, number: str, expected: bool) -> None:
    assert title_matches_number(title, number) is expected


@pytest.mark.parametrize(
    ("name", "expected"),
    [
        ("a.zip", "a.zip"),
        ("../../evil.zip", "evil.zip"),
        ("..\\..\\evil.zip", "evil.zip"),
        ("C:\\x\\y.txt", "y.txt"),
        ("", "file"),
        ("..", "file"),
        ("a<b>:c.txt", "a_b_c.txt"),
        ("CON", "_CON"),
        ("nul.txt", "_nul.txt"),
        ("x" * 300 + ".zip", "x" * 116 + ".zip"),
    ],
)
def test_safe_filename(name: str, expected: str) -> None:
    assert safe_filename(name) == expected


def test_safe_dir_name_never_dot_or_separator() -> None:
    assert safe_dir_name("../x") == "x"
    assert safe_dir_name("...") == "_"
    assert "/" not in safe_dir_name("a/b") and "\\" not in safe_dir_name("a\\b")
