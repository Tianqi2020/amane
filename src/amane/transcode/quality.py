"""按画质分选压缩程度 (纯函数).

画质分 (VMAF) 以原档为准, 但噪点多的片码率给到很高分数也上不去, 因此目标按这部片自己能到的分数定: 先用很高的质量转一次片段作参照,
再找比它低不超过设定分数的最大压缩.
"""

from __future__ import annotations

from dataclasses import dataclass
from itertools import pairwise
from typing import TYPE_CHECKING

from pydantic import BaseModel

if TYPE_CHECKING:
    from collections.abc import Sequence

REFERENCE_CQ = 20.0
"""作参照的那次. 编码器的质量数值越小画质越高, 每小 6 码率大约翻倍."""
_FIRST_GUESS = 28.0
_HIGHEST_CQ = 40.0
_STEP = 0.5
_CLOSE = 0.25
"""超出目标不到这么多分就不再试更大的压缩."""
MAX_TRIALS = 7
"""一次选数值最多新试这么多个."""
BETTER = 0.5
"""与片库现有的一份比, 画质分高这么多才算更好; 差得更少算一样."""


class Trial(BaseModel, frozen=True):
    """用一个质量数值试转全部片段的结果."""

    cq: float
    scores: tuple[float, ...]
    """各片段的平均分."""
    size: int
    """各片段加起来的字节数."""
    seconds: float

    @property
    def mean(self) -> float:
        return sum(self.scores) / len(self.scores)

    @property
    def worst(self) -> float:
        return min(self.scores)

    @property
    def bitrate(self) -> float:
        return self.size * 8 / self.seconds


@dataclass(frozen=True, slots=True)
class Goal:
    loss: float
    """平均分最多比参照低多少."""
    worst_loss: float
    """单个片段最多比参照低多少."""
    enough: float
    """到了这个分数就算达标, 不管参照有多高."""

    def margin(self, trial: Trial, reference: Trial) -> float:
        """超出目标多少分; 负数 = 没达标. 平均与每个片段都要达标, 取最差的一项.

        「够好」那条线上, 单个片段比平均放低 ``worst_loss - loss``: 一个难压的片段不该把整部的目标抬高.
        """
        line = min(reference.mean - self.loss, self.enough)
        floor = self.enough - (self.worst_loss - self.loss)
        return min(
            trial.mean - line,
            *(
                score - min(best - self.worst_loss, floor)
                for score, best in zip(trial.scores, reference.scores, strict=True)
            ),
        )


def _snap(cq: float) -> float:
    return round(cq / _STEP) * _STEP


def next_cq(trials: Sequence[Trial], goal: Goal, limit: int = MAX_TRIALS) -> float | None:
    """接下来试哪个质量数值; 空 = 已经找到, 或 ``trials`` 有 ``limit`` 个了."""
    if not trials:
        return REFERENCE_CQ
    if len(trials) >= limit:
        return None
    reference = trials[0]
    margins = {trial.cq: goal.margin(trial, reference) for trial in trials}
    good = max(cq for cq, margin in margins.items() if margin >= 0)
    bad = min((cq for cq, margin in margins.items() if margin < 0 and cq > good), default=None)
    if good >= _HIGHEST_CQ or (len(trials) > 1 and margins[good] < _CLOSE):
        return None
    if bad is None:
        if len(trials) == 1:
            return _FIRST_GUESS
        before = max(cq for cq in margins if cq < good)
        slope = (margins[before] - margins[good]) / (good - before)
        ahead = margins[good] / slope if slope > 0 else _HIGHEST_CQ
        return min(_snap(good + min(max(ahead, 1.0), 6.0)), _HIGHEST_CQ)
    if bad - good <= _STEP:
        return None
    share = margins[good] / (margins[good] - margins[bad])
    guess = _snap(good + (bad - good) * share)
    return min(max(guess, good + _STEP), bad - _STEP)


def best(trials: Sequence[Trial], goal: Goal) -> Trial:
    """达标的里面压缩最大的. 参照那次总是达标."""
    return max((trial for trial in trials if goal.margin(trial, trials[0]) >= 0), key=lambda trial: trial.cq)


def windows(total: int, length: int, count: int, *, between: bool = False) -> list[tuple[int, int]]:
    """均匀分布的片段: (第一帧, 帧数). ``between``: 换到前一种位置的中间, 用来在没试过的地方核对.

    影片短时少取几段, 各段不重叠.
    """
    length = min(length, total)
    count = max(min(count, total // (length * 2)), 1)
    marks = [index / count for index in range(1, count)] or [0.25] if between else _middles(count)
    found = [(min(max(round(mark * total) - length // 2, 0), total - length), length) for mark in marks]
    assert all(second[0] >= first[0] + length for first, second in pairwise(found))
    return found


def _middles(count: int) -> list[float]:
    return [(index + 0.5) / count for index in range(count)]
