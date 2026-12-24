"""追踪的停止条件: 论坛链接与片库视频是否达到目标 (默认 1080P + 中文字幕, 设置里可改)."""

import pytest

from amane.config import ForumConfig
from amane.db.repos import LibraryInfo, LinkFact
from amane.enums import ForumQuality
from amane.forum.target import library_meets_target, links_meet_target, title_has_subtitle, video_rank

DEFAULT = ForumConfig()


def fact(source: str, title: str, rid: str = "r1") -> LinkFact:
    return LinkFact("ABC-001", source, rid, title, f"{source}:{rid}:{title}")


def test_subtitle_file_plus_1080p_video_link_meets_the_default_target() -> None:
    facts = [fact("subtitle", "ABC-001 外挂字幕"), fact("magnet", "ABC-001 1080P", "r2")]

    assert links_meet_target(facts, DEFAULT)


def test_low_quality_or_unknown_quality_does_not_stop_tracking() -> None:
    assert not links_meet_target([fact("subtitle", "x"), fact("magnet", "ABC-001 720P", "r2")], DEFAULT)
    assert not links_meet_target([fact("subtitle", "x"), fact("magnet", "ABC-001 没有清晰度标记", "r2")], DEFAULT)


def test_video_without_any_subtitle_does_not_meet_default_but_meets_when_subtitle_not_required() -> None:
    facts = [fact("magnet", "ABC-001 4K")]

    assert not links_meet_target(facts, DEFAULT)
    assert links_meet_target(facts, ForumConfig(stop_require_subtitle=False))


def test_subtitle_marked_in_the_video_post_title_counts() -> None:
    assert links_meet_target([fact("magnet", "ABC-001 中文字幕 1080P")], DEFAULT)
    assert not links_meet_target([fact("magnet", "ABC-001 無字幕 1080P")], DEFAULT)


def test_only_a_subtitle_file_is_never_enough() -> None:
    assert not links_meet_target([fact("subtitle", "ABC-001 外挂字幕 4K")], ForumConfig(stop_require_subtitle=False))


def test_min_quality_setting_is_respected() -> None:
    facts = [fact("subtitle", "x"), fact("magnet", "ABC-001 720P", "r2")]

    assert links_meet_target(facts, ForumConfig(stop_min_quality=ForumQuality.Q720P))
    assert not links_meet_target(
        [fact("subtitle", "x"), fact("magnet", "ABC-001 1080P", "r2")], ForumConfig(stop_min_quality=ForumQuality.Q4K)
    )


@pytest.mark.parametrize(
    ("height", "definition", "rank"),
    [
        (2160, None, 4),
        (1080, None, 2),
        (720, None, 1),
        (480, None, 0),
        (None, "4K", 4),
        (None, "1080p", 2),
        (None, None, 0),
    ],
)
def test_video_rank_prefers_measured_height_then_definition(
    height: int | None, definition: str | None, rank: int
) -> None:
    assert video_rank(height, definition) == rank


def library(**kw: object) -> LibraryInfo:
    base: dict[str, object] = {
        "number": "ABC-001",
        "metadata_id": 1,
        "discarded": False,
        "has_video": True,
        "best_height": 1080,
        "has_subtitle": True,
    }
    base.update(kw)
    return LibraryInfo(**base)  # type: ignore[arg-type]


def test_library_video_meeting_target_stops_and_lower_quality_keeps_chasing() -> None:
    assert library_meets_target(library(), DEFAULT)
    assert not library_meets_target(library(best_height=720), DEFAULT)
    assert not library_meets_target(library(has_subtitle=False), DEFAULT)
    assert library_meets_target(library(has_subtitle=False), ForumConfig(stop_require_subtitle=False))


def test_library_missing_discarded_or_without_video_never_meets() -> None:
    assert not library_meets_target(None, DEFAULT)
    assert not library_meets_target(library(has_video=False), DEFAULT)
    assert not library_meets_target(library(discarded=True), DEFAULT)


def test_title_subtitle_marks() -> None:
    assert title_has_subtitle("中文字幕") and title_has_subtitle("ABC-001 中字")
    assert not title_has_subtitle("ABC-001") and not title_has_subtitle("无字幕")
