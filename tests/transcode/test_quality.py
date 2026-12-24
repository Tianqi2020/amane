from __future__ import annotations

import itertools

import pytest

from amane.transcode.quality import REFERENCE_CQ, Goal, Trial, best, next_cq, windows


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
        pytest.param(
            Goal(3, 6, 90), {"ceiling": 99, "knee": 20, "slope": 0.5}, 36.0, id="最差的片段也到了够好的分数就停"
        ),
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
