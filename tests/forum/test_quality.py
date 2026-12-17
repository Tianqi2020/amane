"""帖子标题的清晰度解析与优先级顺序."""

from __future__ import annotations

import pytest

from amane.config import ForumConfig
from amane.enums import ForumQuality as Q
from amane.forum.quality import parse_quality


@pytest.mark.parametrize(
    ("title", "expected"),
    [
        ("[SSIS-961] 4K_60FPS", Q.Q4K_60FPS),
        ("SSIS-961 4K 60fps 中文字幕", Q.Q4K_60FPS),
        ("SSIS-961 [4K]", Q.Q4K),
        ("SSIS-961 UHD", Q.Q4K),
        ("SSIS-961 2160P 30FPS", Q.Q4K),
        ("SSIS-961 2160p60", Q.Q4K_60FPS),
        ("SSIS-961 3840x2160 60帧", Q.Q4K_60FPS),
        ("SSIS-961 1080P_60FPS 外挂字幕", Q.Q1080P_60FPS),
        ("SSIS-961 1080p60", Q.Q1080P_60FPS),
        ("SSIS-961 FHD 60fps", Q.Q1080P_60FPS),
        ("SSIS-961 Full HD", Q.Q1080P),
        ("SSIS-961 全高清", Q.Q1080P),
        ("SSIS-961 1920x1080", Q.Q1080P),
        ("SSIS-961 1080i", Q.Q1080P),
        ("SSIS-961 720P 60fps", Q.Q720P_60FPS),
        ("SSIS-961 720p", Q.Q720P),
        ("SSIS-961 1080P 4K", Q.Q4K),  # 同时写了: 取最高的
        ("SSIS-961 60fps", Q.UNKNOWN),  # 只有帧率没有分辨率
        ("SSNI-720 无码", Q.UNKNOWN),  # 番号里的 720 不算
        ("SSIS-961 MP4KB", Q.UNKNOWN),  # 字母里夹着的 4K 不算
        ("SSIS-961 1080pro", Q.UNKNOWN),
        ("[SSIS-961] HD1080P_60fps", Q.Q1080P_60FPS),  # 开发版库里的真实写法: 字母前缀放行
        ("[SSIS-961] HD720P", Q.Q720P),
        ("[SSIS-961] FHD1080P", Q.Q1080P),
        ("[SSIS-961] 4K60FPS", Q.Q4K_60FPS),
        ("[SSIS-961] 4K60P", Q.Q4K_60FPS),
        ("[SSIS-961] 4KHDR", Q.Q4K),
        ("[SSIS-961] 1080P60FPS", Q.Q1080P_60FPS),
        ("[SSIS-961] 4K 60幀", Q.Q4K_60FPS),
        ("[SSIS-961] 1440P", Q.Q1440P),
        ("[SSIS-961] 1440p 60fps", Q.Q1440P_60FPS),
        ("[SSIS-961] 2K", Q.Q1440P),
        ("[SSIS-961] 2K_60FPS", Q.Q1440P_60FPS),
        ("[SSIS-961] 8K", Q.Q8K),
        ("[SSIS-961] 8K 60fps", Q.Q8K_60FPS),
        ("SSNI-1080 无码", Q.UNKNOWN),
        ("SSNI-720", Q.UNKNOWN),
        ("", Q.UNKNOWN),
        (None, Q.UNKNOWN),
    ],
)
def test_parse_quality(title: str | None, expected: Q) -> None:
    assert parse_quality(title) is expected


DEFAULT = [
    Q.Q8K_60FPS,
    Q.Q8K,
    Q.Q4K_60FPS,
    Q.Q4K,
    Q.Q1440P_60FPS,
    Q.Q1440P,
    Q.Q1080P_60FPS,
    Q.Q1080P,
    Q.Q720P_60FPS,
    Q.Q720P,
    Q.UNKNOWN,
]


def test_default_quality_priority_matches_the_requested_order() -> None:
    assert ForumConfig().ordered_qualities() == DEFAULT


def test_new_tiers_missing_from_an_old_setting_are_inserted_at_their_default_position() -> None:
    old = [
        Q.Q4K_60FPS,
        Q.Q4K,
        Q.Q1080P_60FPS,
        Q.Q1080P,
        Q.Q720P_60FPS,
        Q.Q720P,
        Q.UNKNOWN,
    ]  # 新增 8K / 1440P 之前存下的设置
    assert ForumConfig(quality_priority=old).ordered_qualities() == DEFAULT


def test_unlisted_qualities_go_to_default_places_and_unknown_is_the_final_fallback() -> None:
    cfg = ForumConfig(quality_priority=[Q.Q1080P_60FPS, Q.Q4K_60FPS])
    # 用户把 1080P_60FPS 放在 4K_60FPS 前面: 保持; 没列出的档各自跟在默认顺序里它前一档的后面
    assert cfg.ordered_qualities() == [
        Q.Q8K_60FPS,
        Q.Q8K,
        Q.Q1080P_60FPS,
        Q.Q1080P,
        Q.Q720P_60FPS,
        Q.Q720P,
        Q.Q4K_60FPS,
        Q.Q4K,
        Q.Q1440P_60FPS,
        Q.Q1440P,
        Q.UNKNOWN,
    ]
    assert ForumConfig(quality_priority=[Q.UNKNOWN, Q.Q4K]).ordered_qualities()[:3] == [Q.Q8K_60FPS, Q.Q8K, Q.Q4K_60FPS]


def test_duplicate_qualities_are_rejected() -> None:
    with pytest.raises(ValueError, match="quality_priority"):
        ForumConfig(quality_priority=[Q.Q4K, Q.Q4K])


def test_request_gap_max_must_not_be_below_min() -> None:
    with pytest.raises(ValueError, match="request_gap_max_s"):
        ForumConfig(request_gap_min_s=30, request_gap_max_s=10)
    assert ForumConfig(request_gap_min_s=10, request_gap_max_s=10).request_gap_max_s == 10
