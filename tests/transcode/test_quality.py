from __future__ import annotations

import itertools

import pytest

from amane.config.manager import TranscodeConfig
from amane.transcode.quality import BETTER, REFERENCE_CQ, Goal, Trial, best, next_cq, windows


def _trial(cq: float, *scores: float) -> Trial:
    return Trial(cq=cq, scores=scores, size=round(1e6 * 2 ** ((40 - cq) / 6)), seconds=10)


def _search(goal: Goal, curve: dict[str, float]) -> tuple[Trial, int]:
    """按 ``ceiling - slope * 越过 knee 的部分`` 出分, 模拟一部片."""

    def score(cq: float) -> float:
        return curve["ceiling"] - max(cq - curve["knee"], 0) * curve["slope"]

    trials: list[Trial] = []
    while (cq := next_cq(trials, goal)) is not None:
        assert cq not in {trial.cq for trial in trials}, "同一个数值试了两次"
        trials.append(_trial(cq, score(cq), score(cq) - 1))
    return best(trials, goal), len(trials)


@pytest.mark.parametrize(
    ("goal", "curve", "expected"),
    [
        pytest.param(Goal(3, 6, 95), {"ceiling": 94, "knee": 20, "slope": 0.5}, 26.0, id="达不到够好的分数时按上限减"),
        pytest.param(Goal(3, 6, 90), {"ceiling": 99, "knee": 20, "slope": 0.5}, 37.0, id="到了够好的分数就停"),
        pytest.param(Goal(3, 6, 95), {"ceiling": 99, "knee": 20, "slope": 0.01}, 40.0, id="怎么压都达标"),
        pytest.param(Goal(3, 6, 95), {"ceiling": 80, "knee": 20, "slope": 9}, 20.0, id="一压就不达标"),
    ],
)
def test_search_finds_the_largest_passing_value(goal: Goal, curve: dict[str, float], expected: float) -> None:
    found, tried = _search(goal, curve)
    assert abs(found.cq - expected) <= 0.5
    assert goal.margin(found, _trial(REFERENCE_CQ, curve["ceiling"], curve["ceiling"] - 1)) >= 0
    assert tried <= 7


@pytest.mark.parametrize(
    ("goal", "smaller"),
    [(Goal(1.5, 6, 95), True), (Goal(3, 2, 95), True), (Goal(3, 6, 85), False)],
    ids=["max_loss", "max_loss_worst", "good_enough"],
)
def test_each_part_of_the_goal_changes_the_choice(goal: Goal, smaller: bool) -> None:
    curve = {"ceiling": 94, "knee": 20, "slope": 0.5}
    usual, changed = _search(Goal(3, 6, 95), curve)[0], _search(goal, curve)[0]
    assert (changed.cq < usual.cq - 1) if smaller else (changed.cq > usual.cq + 1)


def test_the_worst_segment_counts() -> None:
    goal = Goal(loss=3, worst_loss=5, enough=99)
    reference = _trial(20, 95, 95, 95, 95)
    assert goal.margin(_trial(28, 95, 95, 95, 88), reference) < 0
    assert goal.margin(_trial(28, 94, 94, 94, 91), reference) >= 0


@pytest.mark.parametrize(("limit", "more"), [(7, False), (10, True)])
def test_the_limit_counts_every_trial_given(limit: int, more: bool) -> None:
    trials = [_trial(20 + step, 99 - step / 100) for step in range(7)]
    assert (next_cq(trials, Goal(3, 6, 95), limit) is not None) is more


@pytest.mark.parametrize(
    ("scores", "passes"),
    [
        ((95, 95, 95, 89), True),
        ((95, 95, 95, 87.9), False),
        ((92, 92, 92, 92), True),
        ((91.9, 91.9, 91.9, 91.9), False),
    ],
    ids=["难压的片段低一点可以", "低太多不行", "平均刚到", "平均差一点"],
)
def test_one_hard_clip_may_fall_below_good_enough(scores: tuple[float, ...], passes: bool) -> None:
    """单个片段的「够好」线比平均低 ``worst_loss - loss``."""
    goal = Goal(loss=1, worst_loss=5, enough=92)
    reference = _trial(20, 99, 99, 99, 99)
    assert (goal.margin(_trial(28, *scores), reference) >= 0) is passes


_FILMS: dict[str, tuple[float, dict[float, tuple[float, ...]]]] = {
    # 片库现有那一份的平均分, 与实测的 {cq: 各片段分} (VMAF v1, 8 段). cq 20 的参照没测过, 按最近两点的斜率外推.
    "SSNI-842": (
        93.41,
        {
            27: (93.4, 97.6, 95.9, 94.5, 95.7, 94.6, 95.6, 94.5),
            28: (92.9, 97.3, 95.6, 93.7, 95.1, 94.1, 95.0, 93.7),
            29.5: (92.0, 96.5, 95.0, 92.4, 94.4, 93.1, 93.7, 92.4),
        },
    ),
    "DDHH-009": (
        91.33,
        {
            24: (93.3, 91.5, 94.6, 91.6, 94.6, 91.4, 93.6, 94.3),
            26: (92.3, 90.4, 93.4, 90.5, 93.6, 90.2, 92.3, 92.8),
            28: (91.2, 89.1, 92.0, 89.4, 92.4, 89.1, 91.0, 91.1),
        },
    ),
    "SSIS-371": (
        88.19,
        {
            24: (99.3, 96.9, 96.2, 99.1, 97.8, 96.2, 97.0, 98.6),
            28: (97.9, 94.1, 93.8, 96.7, 95.2, 94.5, 94.1, 96.4),
            32: (96.0, 90.2, 90.3, 92.9, 91.2, 92.3, 89.6, 93.2),
            36: (93.1, 85.1, 85.4, 88.1, 86.8, 89.1, 84.2, 89.1),
        },
    ),
}


def _measured(film: str, profile: str) -> float:
    """按 ``profile`` 档给实测过的片选出的 cq; 两点之间与两端按直线推, 不超过 100."""
    held, curve = _FILMS[film]
    wanted = TranscodeConfig().profiles[profile]
    goal = Goal(wanted.max_loss, wanted.max_loss_worst, max(wanted.good_enough, held + BETTER + 0.1))
    points = sorted(curve)
    trials: list[Trial] = []
    while (cq := next_cq(trials, goal)) is not None:
        low, high = next((pair for pair in itertools.pairwise(points) if cq <= pair[1]), points[-2:])
        share = (cq - low) / (high - low)
        trials.append(
            _trial(cq, *(min(a + (b - a) * share, 100) for a, b in zip(curve[low], curve[high], strict=True)))
        )
    return best(trials, goal).cq


@pytest.mark.parametrize(
    ("film", "low", "high"), [("SSNI-842", 28.5, 29.5), ("DDHH-009", 25.0, 26.0), ("SSIS-371", 31.0, 32.0)]
)
def test_the_default_profiles_on_measured_films(film: str, low: float, high: float) -> None:
    assert low <= _measured(film, "小") <= high
    assert _measured(film, "大") < _measured(film, "小")
    if film == "SSIS-371":
        assert 27.5 <= _measured(film, "大") <= 29.0


@pytest.mark.parametrize(
    ("total", "length", "count", "between", "expected"),
    [
        (10_000, 300, 8, False, 8),
        (10_000, 300, 4, True, 3),
        (900, 300, 8, False, 1),
        (900, 300, 4, True, 1),
        (100, 300, 8, False, 1),
        (1, 300, 8, False, 1),
    ],
)
def test_windows_stay_inside_and_apart(total: int, length: int, count: int, between: bool, expected: int) -> None:
    spans = windows(total, length, count, between=between)
    assert len(spans) == expected
    assert all(first >= 0 and size >= 1 and first + size <= total for first, size in spans)
    assert all(a + size <= b for (a, size), (b, _) in itertools.pairwise(spans))


def test_check_positions_differ_from_the_sampled_ones() -> None:
    sampled, checked = windows(200_000, 300, 8), windows(200_000, 300, 4, between=True)
    assert not {first for first, _ in sampled} & {first for first, _ in checked}
