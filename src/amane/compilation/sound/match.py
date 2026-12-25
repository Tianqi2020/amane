"""两部片的声纹比一次: 合集里哪几段与原片的哪几段是同一段声音."""

from __future__ import annotations

from dataclasses import dataclass

import numpy as np

from .prints import FRAMES_PER_SECOND, SoundPrint

__all__ = ["MIN_SECONDS", "Heard", "compare"]

MIN_SECONDS = 300
"""合计对上这么多秒才算收录. 同系列的片共用片头与片尾的声音, 实测无关的片最多对上 150 秒."""
_WINDOW_S = 10
_BATCH_WINDOWS = 30
_VOTES, _SURE_VOTES = 60, 300
"""一窗到前一个票数算疑似; 连着两窗以上, 或单独一窗到后一个票数, 才算一段. 实测真的在 1,000 票以上, 认错的都是零星一窗、不过 140."""
_TOO_COMMON = 120
"""在原片里出现次数多于它的哈希不投票."""
_TOP = 3


@dataclass(frozen=True, slots=True)
class Heard:
    """比较的结果. 各段的时间单位都是秒."""

    spans: tuple[tuple[int, int, int], ...] = ()
    """(合集里的起点, 终点, 原片里的起点), 按合集里的先后."""

    @property
    def seconds(self) -> int:
        return sum(end - start for start, end, _ in self.spans)

    @property
    def matched(self) -> bool:
        return self.seconds >= MIN_SECONDS


@dataclass(slots=True)
class _Run:
    first: int
    last: int
    shift: int
    votes: int
    windows: int = 1


def compare(compilation: SoundPrint, source: SoundPrint) -> Heard:
    """(同步, 约 1–3 秒)"""
    kept: list[_Run] = []
    runs = [run for run in _runs(_votes(compilation, source)) if run.last > run.first or run.votes >= _SURE_VOTES]
    for run in sorted(runs, key=lambda run: -run.votes * run.windows):
        if not any(run.first <= other.last and run.last >= other.first for other in kept):
            kept.append(run)
    return Heard(
        tuple(
            (
                run.first * _WINDOW_S,
                (run.last + 1) * _WINDOW_S,
                max(0, round(run.first * _WINDOW_S - run.shift / FRAMES_PER_SECOND)),
            )
            for run in sorted(kept, key=lambda run: run.first)
        )
    )


def _runs(votes: list[tuple[int, int, int]]) -> list[_Run]:
    """时间差相同、前后相接的几窗合成一段."""
    runs: list[_Run] = []
    for window, shift, count in sorted((vote for vote in votes if vote[2] >= _VOTES), key=lambda v: (v[1], v[0])):
        run = next((r for r in runs if abs(r.shift - shift) <= 2 and 0 <= window - r.last <= 3), None)
        if run is None:
            runs.append(_Run(window, window, shift, count))
        else:
            run.last, run.votes, run.windows = window, max(run.votes, count), run.windows + 1
    return runs


def _votes(compilation: SoundPrint, source: SoundPrint) -> list[tuple[int, int, int]]:
    """合集每一窗里, 与原片在哪几个时间差上对得最齐: (第几窗, 时间差, 票数)."""
    if not len(compilation.frames) or not len(source.frames):
        return []
    order = np.argsort(source.hashes, kind="stable")
    hashes, places = source.hashes[order], source.frames[order].astype(np.int64)
    frames = compilation.frames.astype(np.int64)
    width = int(_WINDOW_S * FRAMES_PER_SECOND)
    batch = _BATCH_WINDOWS * width
    out: list[tuple[int, int, int]] = []
    for start in range(0, int(frames[-1]) + 1, batch):  # 分批算, 不让内存一下子涨上去
        first, last = np.searchsorted(frames, [start, start + batch])
        wanted = compilation.hashes[first:last]
        low = np.searchsorted(hashes, wanted, "left")
        count = np.searchsorted(hashes, wanted, "right") - low
        useful = (count > 0) & (count <= _TOO_COMMON)
        low, count, at = low[useful], count[useful], frames[first:last][useful]
        if not len(at):
            continue
        ends = np.cumsum(count)
        inside = np.arange(ends[-1]) - np.repeat(ends - count, count)
        here = np.repeat(at, count)
        shifts = here - places[np.repeat(low, count) + inside]
        base = int(shifts.min())
        cells, hits = np.unique((here // width << 32) + (shifts - base), return_counts=True)
        total = hits.copy()
        for side in (-1, 1):  # 时间差差一帧的算同一个
            near = np.minimum(np.searchsorted(cells, cells + side), len(cells) - 1)
            total += np.where(cells[near] == cells + side, hits[near], 0)
        windows = cells >> 32
        for window in np.unique(windows):
            a, b = np.searchsorted(windows, [window, window + 1])
            out += [
                (int(window), int(cells[best] & 0xFFFFFFFF) + base, int(total[best]))
                for best in a + np.argsort(total[a:b])[::-1][:_TOP]
            ]
    return out
