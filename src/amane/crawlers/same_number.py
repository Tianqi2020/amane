"""同号多部片 (同一番号在来源里对应不同年代 / 不同片商的作品) 时, 按证据挑这次要的那一部.

证据只有三类: 文件时长、文件名 / 目录名里的线索 (片商、系列、演员名)、别的独立来源 (聚合层核对, 不在这里).
旧 NFO 的线索 (``SearchHint``) 只作旁证: 必须与文件时长互相印证才算数, 单独指向某一部时不选.
挑不准时返回「未定」, 调用方不写入这一来源的结果, 不猜.
"""

from collections.abc import Callable, Generator, Sequence
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from typing import Any

from .hint import hint_matches
from .models import FileDuration, MediaMetadata, SearchHint

#: 最接近的候选与文件时长相差不超过这么多分钟, 才可能凭片长单独选定.
CLOSEST_MAX_MINUTES = 3.0
#: 第二接近的候选至少要差这么多分钟 (且至少是最接近者的 2 倍), 片长才算分得开.
RUNNER_UP_MIN_MINUTES = 5.0
RUNNER_UP_RATIO = 2.0
#: 两个候选发行年份相差超过这么多年算不同的片.
DISTINCT_YEAR_GAP = 1


@dataclass(frozen=True)
class Candidate:
    """一个同号候选: ``key`` 是调用方用来认它的键 (网址 / cid), 其余是比对用的页面事实."""

    key: str
    runtime: int | None
    maker: str = ""
    """规范化后的片商 (空 = 页面没有)."""
    year: int | None = None
    path_clue: bool = False
    """文件名 / 目录名里出现了这个候选的片商 / 系列 / 演员."""
    detail: str = ""
    """展示用的一行 (cid / 片商 / 日期 / 片长 / 标题), 写进身份待审的差异行."""
    hint_match: bool = False
    """旧 NFO 线索 (年份 / 片商 / 演员) 与这个候选吻合. 只作旁证."""


@dataclass(frozen=True)
class Selection:
    key: str | None = None
    ambiguous: bool = False
    """同号多部片仍分不出 (调用方不能写入这一来源的结果, 交身份待审)."""
    candidates: tuple[Candidate, ...] = ()
    """未定时片长都在容差内的候选 (写身份待审用)."""
    basis: str = ""
    """依据 (写日志): ``single`` / ``same_film`` / ``duration`` / ``path_clue`` / ``hint_with_duration``."""


def is_distinct(a: Candidate, b: Candidate) -> bool:
    if a.maker and b.maker and a.maker != b.maker:
        return True
    return a.year is not None and b.year is not None and abs(a.year - b.year) > DISTINCT_YEAR_GAP


def _gap_minutes(c: Candidate, fd: FileDuration) -> float:
    return abs((c.runtime or 0) * 60 - fd.seconds) / 60


def clearly_closer(fd: FileDuration, runtime: int | None, others: Sequence[int | None]) -> bool:
    """``runtime`` 与文件时长相差不超过 3 分钟, 且 ``others`` 里每个有片长的都至少差它的 2 倍且不少于 5 分钟 (片长分得开); 没有可比的片长为假."""
    if not runtime or runtime <= 0:
        return False
    best = abs(runtime * 60 - fd.seconds) / 60
    if best > CLOSEST_MAX_MINUTES:
        return False
    gaps = [abs(r * 60 - fd.seconds) / 60 for r in others if r and r > 0]
    return bool(gaps) and all(g >= max(RUNNER_UP_MIN_MINUTES, RUNNER_UP_RATIO * best) for g in gaps)


def select_by_evidence(cands: Sequence[Candidate], fd: FileDuration) -> Selection:
    """候选 (保持调用方给的优先顺序) 里选与文件吻合的那部.

    - 片长在容差内的只有一部: 选它. 没有: 不下结论 (``key`` 为空且不算未定, 调用方照原排序).
    - 容差内有多部、互相不是不同的片 (片商相同且年份相近): 取排在最前的.
    - 容差内有多部不同的片: 先看片长是否分得开 (最接近的差不超过 3 分钟, 第二接近的差至少是它的 2 倍且不少于 5 分钟);
      其次看文件名 / 目录名线索是否只指向其中一部; 最后看旧 NFO 线索, 但它必须指向的恰好是片长最接近的那部才算数.
      都挑不出: 未定.
    """
    in_tol = [c for c in cands if fd.matches(c.runtime) is True]
    if not in_tol:
        return Selection()
    if len(in_tol) == 1:
        return Selection(in_tol[0].key, basis="single")
    if not any(is_distinct(a, b) for i, a in enumerate(in_tol) for b in in_tol[i + 1 :]):
        return Selection(in_tol[0].key, basis="same_film")
    ranked = sorted(in_tol, key=lambda c: _gap_minutes(c, fd))
    best, runner = _gap_minutes(ranked[0], fd), _gap_minutes(ranked[1], fd)
    if best <= CLOSEST_MAX_MINUTES and runner >= max(RUNNER_UP_MIN_MINUTES, RUNNER_UP_RATIO * best):
        return Selection(ranked[0].key, basis="duration")
    clued = [c for c in in_tol if c.path_clue]
    if len(clued) == 1:
        return Selection(clued[0].key, basis="path_clue")
    hinted = [c for c in in_tol if c.hint_match]
    if len(hinted) == 1 and hinted[0].key == ranked[0].key and best < runner:
        return Selection(hinted[0].key, basis="hint_with_duration")
    return Selection(ambiguous=True, candidates=tuple(in_tol))


UNDECIDED_DIMENSION = "same_number"
"""身份待审里「同号多部未定」的维度名 (``SiteExclusion.dimensions``)."""

_UNDECIDED: ContextVar[list[dict[str, Any]] | None] = ContextVar("same_number_undecided", default=None)


@contextmanager
def undecided_scope() -> Generator[list[dict[str, Any]]]:
    """块内 (含其中创建的任务) 来源报告的「同号多部未定」收进返回的列表, 由刮削处理器转成身份待审."""
    notes: list[dict[str, Any]] = []
    token = _UNDECIDED.set(notes)
    try:
        yield notes
    finally:
        _UNDECIDED.reset(token)


def current_undecided() -> list[dict[str, Any]]:
    """本次刮削里来源报告的「同号多部未定」."""
    return list(_UNDECIDED.get() or ())


def report_undecided(site: str, cands: Sequence[Candidate], fd: FileDuration | None) -> None:
    """来源挑不出同号的哪一部时登记一条存疑 (形状同 ``SiteExclusion.to_dict``); 不在 ``undecided_scope`` 里时什么也不做.

    差异行: ``nfo`` 是文件时长, ``online`` 是各候选的 cid / 片商 / 日期 / 片长, 界面按「标题」行显示."""
    notes = _UNDECIDED.get()
    if notes is None:
        return
    minutes = f"文件时长 {fd.seconds / 60:.1f} 分" if fd is not None else "文件时长未知"
    notes.append(
        {
            "site": site,
            "cache_keys": [],
            "main_sites": [],
            "conflicts_with": [],
            "dimensions": [UNDECIDED_DIMENSION],
            "comparisons": {},
            "differences": [
                {"field": "title", "nfo": minutes, "online": c.detail or c.key, "site": site} for c in cands
            ],
            "needs_review": True,
        }
    )


def path_clue(meta: MediaMetadata, path_text: str, norm: Callable[[str | None], str]) -> bool:
    """文件名 / 目录名里有这部片的片商、发行商、系列或演员名 (规范化后, 至少 3 个字符的名字才算, 免得短词误中)."""
    if not path_text:
        return False
    names = [meta.studio, meta.publisher, meta.series, *(a.name for a in meta.actors)]
    return any(len(key := norm(name)) >= 3 and key in path_text for name in names if name)


def hint_supports(meta: MediaMetadata, hint: SearchHint | None) -> bool:
    return hint is not None and hint_matches(meta, hint)
