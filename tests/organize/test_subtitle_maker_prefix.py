"""(fork) 字幕名带厂商数字前缀 (``36ABC-123.srt``): 文件夹里只有一部正片时算它的, 整理时跟着改名走."""

from __future__ import annotations

import pytest

from amane.parsing.file_info import SubtitleIndex, subtitle_suffix

EXTENSIONS = [".srt"]


@pytest.mark.parametrize(
    ("siblings", "video", "found", "unclaimed"),
    [
        pytest.param(["AIAV-579.mp4", "36AIAV-579.srt"], "AIAV-579.mp4", ["36AIAV-579.srt"], [], id="只有一部"),
        pytest.param(
            ["AIAV-579.mp4", "36AIAV-579.chs.srt", "AIAV-579-trailer.mp4"],
            "AIAV-579.mp4",
            ["36AIAV-579.chs.srt"],
            [],
            id="预告片不算另一部",
        ),
        pytest.param(
            ["AIAV-579-cd1.mp4", "AIAV-579-cd2.mp4", "36AIAV-579-cd2.srt"],
            "AIAV-579-cd2.mp4",
            ["36AIAV-579-cd2.srt"],
            [],
            id="分段是同一部",
        ),
        pytest.param(
            ["AIAV-579.mp4", "AIAV-566.mp4", "36AIAV-579.srt"],
            "AIAV-579.mp4",
            [],
            ["36AIAV-579.srt"],
            id="几部正片: 不认, 报出来",
        ),
        pytest.param(["AIAV-579.mp4", "36AIAV-566.srt"], "AIAV-579.mp4", [], [], id="番号不同"),
        pytest.param(["AIAV-579.mp4", "AIAV-579.srt"], "AIAV-579.mp4", ["AIAV-579.srt"], [], id="不带前缀照旧"),
    ],
)
def test_maker_prefix(siblings: list[str], video: str, found: list[str], unclaimed: list[str]) -> None:
    index = SubtitleIndex(siblings, EXTENSIONS)
    assert (index.find(video), index.unclaimed_prefixed(video)) == (found, unclaimed)


def test_renamed_with_the_video_keeps_the_language_tag() -> None:
    assert subtitle_suffix("AIAV-579.mp4", "36AIAV-579.chs.srt") == ".chs"
