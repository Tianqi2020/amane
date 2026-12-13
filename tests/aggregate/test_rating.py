"""综合评分: 人数加权 + 贝叶斯修正的取值与边界."""

import pytest

from amane.aggregate.rating import compute_rating, score_counts_from_raw
from amane.config import RatingConfig, RatingMode

_WEIGHTED = RatingConfig(prior_mean=8.0)  # 用例按 C=8 推算, 与默认值脱钩
_PRIORITY = RatingConfig(mode=RatingMode.PRIORITY)


@pytest.mark.parametrize(
    ("scores", "counts", "cfg", "locked", "expected"),
    [
        # 无评分
        ({}, {}, _WEIGHTED, False, None),
        ({}, {"a": 5}, _PRIORITY, False, None),
        ({}, {}, _WEIGHTED, True, None),
        # priority 与锁定: 取首值, 不修正不取整
        ({"a": 7.0, "b": 9.0}, {"a": 100, "b": 100}, _PRIORITY, False, 7.0),
        ({"local_nfo": 9.0, "a": 6.0}, {}, _PRIORITY, False, 9.0),
        ({"a": 7.123, "b": 9.0}, {"a": 100, "b": 100}, _WEIGHTED, True, 7.123),
        # 带人数: R = (30*6 + 70*9) / 100 = 8.1, (100*8.1 + 10*8) / 110
        ({"a": 6.0, "b": 9.0}, {"a": 30, "b": 70}, _WEIGHTED, False, 8.09),
        # 缺人数 / 0 / 负数一律按 assumed_votes (20): R = 7.5, (40*7.5 + 80) / 50
        ({"a": 6.0, "b": 9.0}, {}, _WEIGHTED, False, 7.6),
        ({"a": 6.0, "b": 9.0}, {"a": None, "b": None}, _WEIGHTED, False, 7.6),
        ({"a": 6.0, "b": 9.0}, {"a": 0, "b": -3}, _WEIGHTED, False, 7.6),
        # 单站人数封顶 100: 权重 (100, 10)
        ({"a": 6.0, "b": 9.0}, {"a": 1000, "b": 10}, _WEIGHTED, False, 6.42),
        # max_votes_per_site = 0 不封顶: 权重 (1000, 10)
        ({"a": 6.0, "b": 9.0}, {"a": 1000, "b": 10}, RatingConfig(prior_mean=8.0, max_votes_per_site=0), False, 6.05),
        # 封顶同样作用于缺人数的假定值
        ({"a": 6.0}, {}, RatingConfig(prior_mean=8.0, assumed_votes=500, max_votes_per_site=50), False, 6.33),
        # min_votes = 0: 不修正, 即人数加权平均
        ({"a": 6.0}, {"a": 5}, RatingConfig(min_votes=0), False, 6.0),
        ({"a": 6.0, "b": 9.0}, {"a": 30, "b": 70}, RatingConfig(min_votes=0), False, 8.1),
        # 两票满分向先验均分收缩: (2*10 + 10*8) / 12
        ({"a": 10.0, "b": 10.0}, {"a": 1, "b": 1}, _WEIGHTED, False, 8.33),
        # local_nfo 有其它来源时不参与; 与顺序无关
        ({"local_nfo": 9.5, "a": 6.0}, {}, _WEIGHTED, False, 6.67),
        ({"a": 6.0, "local_nfo": 9.5}, {"local_nfo": 9999}, _WEIGHTED, False, 6.67),
        # 只有 local_nfo 时采用它: (20*9.5 + 10*8) / 30
        ({"local_nfo": 9.5}, {}, _WEIGHTED, False, 9.0),
        # 越界输入夹到 0-10
        ({"a": 15.0}, {}, _WEIGHTED, False, 10.0),
        ({"a": -5.0}, {}, _WEIGHTED, False, 0.0),
    ],
)
def test_compute_rating(
    scores: dict[str, float], counts: dict[str, int | None], cfg: RatingConfig, locked: bool, expected: float | None
) -> None:
    assert compute_rating(scores, counts, cfg, locked=locked) == expected


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ({}, {}),
        ({"dmm": {"score_count": 20}, "javdb": {"score_count": 1074}}, {"dmm": 20, "javdb": 1074}),
        # 缺键 (旧快照)、None、非正数、非整数与布尔都视为没有
        (
            {"a": {}, "b": {"score_count": None}, "c": {"score_count": 0}, "d": {"score_count": -2}},
            {"a": None, "b": None, "c": None, "d": None},
        ),
        ({"a": {"score_count": "12"}, "b": {"score_count": 3.5}, "c": {"score_count": True}}, dict.fromkeys("abc")),
        # 存量坏数据: 快照不是字典
        ({"a": None, "b": ["x"], "c": {"score_count": 7}}, {"a": None, "b": None, "c": 7}),
    ],
)
def test_score_counts_from_raw(raw: dict[str, object], expected: dict[str, int | None]) -> None:
    assert score_counts_from_raw(raw) == expected
