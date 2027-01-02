"""同号多部片 (同一番号在来源里对应不同年代 / 不同片商的作品) 时, 按证据挑这次要的那一部.

证据只有三类: 文件时长、文件名 / 目录名里的线索 (片商、系列、演员名、年份)、别的独立来源 (聚合层核对, 不在这里).
文件时长为准: 文件名 / 目录名线索与片长打架时选片长指向的那部. 旧 NFO 不是线索 (用户 12-19 定: 本地 NFO 不能否定片长的判断,
也不能拿它反查网上数据); ``SearchHint`` 只取条目自己的 variant 年份与已有值, 且只在片长分不开时作旁证.
挑不准时返回「未定」, 调用方不写入这一来源的结果, 不猜.
"""

import re
import unicodedata
from collections.abc import Callable, Generator, Iterable, Sequence
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from typing import Any, TypedDict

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
    """条目线索 (variant 年份 / 条目已有的片商 / 演员, 不含旧 NFO) 与这个候选吻合. 只作旁证."""
    year_clue: bool = False
    """文件名 / 目录名里有一个年份 (前后不是数字的 4 位年份), 与这个候选的发行年份相同."""
    film: str = ""
    """来源自己能判定的「同一部片」分组键 (空 = 不知道): 两边都有时直接按它判是不是同一部, 不再看片商 / 年份
    (r18.dev 镜像里同一部片的配信行与通販行片商 id 可能不同, 如 BAZX-148 的 40586 与 40071)."""
    title: str = ""
    """(fork, Q566) 去掉版次附注、规范化后的标题 (空 = 不知道)."""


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
    if a.film and b.film:
        return a.film != b.film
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


def _one_film(cands: Sequence[Candidate]) -> Candidate | None:
    """``cands`` 非空且两两都不是不同的片时返回排在最前的那个 (同一部片的几个商品), 否则 None."""
    if not cands or any(is_distinct(a, b) for i, a in enumerate(cands) for b in cands[i + 1 :]):
        return None
    return cands[0]


def _separated(best: Candidate, cands: Sequence[Candidate], fd: FileDuration) -> bool:
    """片长分得开: 与 ``best`` 不是同一部的每个有片长的候选, 与文件的差都至少是 ``best`` 的 2 倍且不少于 5 分钟;
    其中还有片长也在容差内的, ``best`` 自己要差不超过 3 分钟."""
    best_gap = _gap_minutes(best, fd)
    others = [c for c in cands if c.runtime and c.runtime > 0 and is_distinct(best, c)]
    if any(_gap_minutes(c, fd) < max(RUNNER_UP_MIN_MINUTES, RUNNER_UP_RATIO * best_gap) for c in others):
        return False
    return best_gap <= CLOSEST_MAX_MINUTES or not any(fd.matches(c.runtime) is True for c in others)


def _only_editions(cands: Sequence[Candidate]) -> bool:
    years = [c.year for c in cands if c.year is not None]
    return (
        bool(cands[0].title)
        and len({c.title for c in cands}) == 1
        and (not years or max(years) - min(years) <= DISTINCT_YEAR_GAP)
    )


def select_by_evidence(cands: Sequence[Candidate], fd: FileDuration, *, decisive: bool = False) -> Selection:
    """候选 (保持调用方给的优先顺序) 里选与文件吻合的那部. 候选要尽量是这个番号在来源里的全部条目 (不只前一两个).

    - 候选都是同一部片 (片商相同、年份相近; 只是几个商品): 片长在容差内的取排在最前的, 没有就不下结论
      (``key`` 为空且不算未定, 调用方照原排序).
    - 有不同的片时, 依次看:
      1. 片长: 最接近文件的那部在容差内, 且与其余每部不同的片都分得开 (``_separated``) 时选它; 文件名 / 目录名线索
         只指向另一部片时两种证据打架, 以片长为准 (线索来自文件名 / 目录名, 不能否定实测片长).
      2. 片长分不开的几部 (容差内的, 加上差距与最接近者相近的): 文件名 / 目录名线索 (片商 / 厂牌 / 系列 / 演员名) 只指向其中一部片时选它;
         其次是路径里的年份只对得上其中一部片; 再次是条目线索, 它必须指向的恰好是片长最接近、且在容差内的那部才算数.
      3. 没有一部的片长在容差内: 文件名 / 目录名与路径年份线索不能单独定片 (旧软件按旧刮削结果起的名, 与旧 NFO 同源);
         只有「最接近的不算差很远、其余不同的片都差很远」时的最接近者, 或最接近、不算差很远、又是条目线索唯一指向的那部; 否则未定.
    0. ``decisive`` (聚合层按多个独立站点组的一致结论定下了是哪一部, 见 ``SearchHint.decisive``) 且候选里有与它吻合的一部: 直接选它.
      都挑不出: 未定 (调用方不写入这一来源的任何一部, 交身份待审).
    """
    in_tol = [c for c in cands if fd.matches(c.runtime) is True]
    if in_tol and len(cands) > 1 and _only_editions(cands):
        # (fork, Q566, 清单 A-15) 标题去掉版次附注后完全相同、发行年份相近: 只是版次不同的几个条目, 取片长与文件最接近的
        return Selection(min(in_tol, key=lambda c: _gap_minutes(c, fd)).key, basis="edition")
    if decisive and _one_film(cands) is None and (agreed := _one_film([c for c in cands if c.hint_match])) is not None:
        # (fork) 聚合层核对出的多数一致的那部片 (``SearchHint.decisive``): 先于片长与路径线索. 同一部片的几个商品里取片长在容差内排最前的.
        same = [c for c in cands if not is_distinct(agreed, c)]
        return Selection(next((c for c in same if c in in_tol), agreed).key, basis="consensus")
    if _one_film(cands) is not None:
        return Selection(in_tol[0].key, basis="single" if len(in_tol) == 1 else "same_film") if in_tol else Selection()
    timed = sorted((c for c in cands if c.runtime and c.runtime > 0), key=lambda c: _gap_minutes(c, fd))
    clue = _one_film([c for c in cands if c.path_clue])
    year_clue = _one_film([c for c in cands if c.year_clue])  # 只在片长已打平 (下面 contenders) 时作参考
    if not timed:
        # 都没有片长, 有不同的片: 片长无从比对. 目录名 / 年份线索来自旧软件按旧刮削结果起的名, 与旧 NFO 同源, 不能单独定片 (用户 12-19 定), 未定.
        return Selection(ambiguous=True, candidates=tuple(cands))
    best = timed[0]
    if fd.matches(best.runtime) is True and _separated(best, cands, fd):
        # 片长指向一部、目录名 / 文件名线索指向另一部 (ABF-083: 文件是 MGS 加长版, 片长反而贴近同号的 2015 年旧片): 线索与片长
        # 打架时以实测片长为准 (旧 NFO 不再有资格否定片长, 用户 12-19 定).
        others_in_tol = any(is_distinct(best, c) for c in in_tol)
        return Selection(best.key, basis="duration" if others_in_tol else "single")
    if not in_tol:
        # 都不在容差内: 最接近的那部不算「差很远」(``FileDuration.far_from``) 而其余不同的片都差很远时, 仍认它 (MOON-003 的 2000 分文件对 2317 分总集编).
        closest = (
            best
            if fd.far_from(best.runtime) is False
            and all(fd.far_from(c.runtime) is True for c in timed if is_distinct(best, c))
            else None
        )
        if closest is not None:
            return Selection(closest.key, basis="closest")
        hinted = _one_film([c for c in timed if c.hint_match])
        if (
            hinted is not None
            and not is_distinct(hinted, best)
            and fd.far_from(best.runtime) is False
            and all(_gap_minutes(best, fd) < _gap_minutes(c, fd) for c in timed if is_distinct(best, c))
        ):
            # 片长最接近、又是条目线索唯一指向的那部 (ABF-084: 文件 155.8 分是 MGS 加长版, 2024 年通販 140 分对 2015 年旧片 120 分):
            # 两条独立证据一致, 选它.
            return Selection(best.key, basis="hint_with_duration")
        return Selection(ambiguous=True, candidates=tuple(timed))
    window = max(RUNNER_UP_MIN_MINUTES, RUNNER_UP_RATIO * _gap_minutes(best, fd))
    contenders = [c for c in cands if c in in_tol or (c in timed and _gap_minutes(c, fd) < window)]
    clued = _one_film([c for c in contenders if c.path_clue])
    if clued is not None and (clue is None or not is_distinct(clued, clue)):
        return Selection(clued.key, basis="path_clue")
    dated = _one_film([c for c in contenders if c.year_clue])
    if clued is None and dated is not None and (year_clue is None or not is_distinct(dated, year_clue)):
        return Selection(dated.key, basis="path_year")
    hinted = _one_film([c for c in contenders if c.hint_match])
    if (
        hinted is not None
        and not is_distinct(hinted, best)
        and fd.matches(best.runtime) is True
        and all(_gap_minutes(best, fd) < _gap_minutes(c, fd) for c in contenders if c.runtime and is_distinct(best, c))
    ):
        return Selection(best.key, basis="hint_with_duration")
    return Selection(ambiguous=True, candidates=tuple(contenders))


UNDECIDED_DIMENSION = "same_number"
"""身份待审里「同号多部未定」的维度名 (``SiteExclusion.dimensions``)."""


class UndecidedNote(TypedDict):  # (fork) 键与 ``SiteExclusion.to_dict`` 一致
    site: str
    cache_keys: list[str]
    main_sites: list[str]
    conflicts_with: list[str]
    dimensions: list[str]
    comparisons: dict[str, Any]
    differences: list[dict[str, str]]
    needs_review: bool


_UNDECIDED: ContextVar[list[UndecidedNote] | None] = ContextVar("same_number_undecided", default=None)


@contextmanager
def undecided_scope() -> Generator[list[UndecidedNote]]:
    """块内 (含其中创建的任务) 来源报告的「同号多部未定」收进返回的列表, 由刮削处理器转成身份待审."""
    notes: list[UndecidedNote] = []
    token = _UNDECIDED.set(notes)
    try:
        yield notes
    finally:
        _UNDECIDED.reset(token)


@contextmanager
def node_undecided_scope() -> Generator[list[UndecidedNote]]:
    """一个节点 (站 + 语言) 自己的「未定」收集层: 同一部片同一站的几个语言节点并发取数时, 各自只看自己报的, 不串到别的节点;
    节点结束后并回外层 (``undecided_scope``) 的列表, 外层没有时丢弃 (本节点内仍能判断)."""
    parent = _UNDECIDED.get()
    notes: list[UndecidedNote] = []
    token = _UNDECIDED.set(notes)
    try:
        yield notes
    finally:
        _UNDECIDED.reset(token)
        if parent is not None:
            parent.extend(notes)


def current_undecided() -> list[UndecidedNote]:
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


def norm_text(value: str | None) -> str:
    """比对用的规范化: NFKC、折叠大小写、去掉标点 / 空白 / 控制字符 (``SUKESUKE＃`` 与目录名 ``SUKESUKE#`` 相同)."""
    text = unicodedata.normalize("NFKC", value or "").casefold()
    return "".join(ch for ch in text if unicodedata.category(ch)[0] not in "PZC")


#: 路径里能当线索的名字至少这么多个字符 (规范化后), 免得短词误中.
CLUE_MIN_CHARS = 3
#: 纯假名的名字 (「さくら」「あおい」这类常见读音) 更容易碰巧出现在路径里, 至少要这么多个字符.
KANA_CLUE_MIN_CHARS = 4

_KANA_ONLY = re.compile(r"[\u3041-\u3096\u30a1-\u30fa\u30fc\u30fd\u30fe]+")


def path_segments(file_path: str | None, norm: Callable[[str | None], str] = norm_text) -> tuple[str, ...]:
    """文件路径按目录名 / 文件名拆开、各自规范化 (去掉空段). 线索只在单个名字里找, 不在整条路径拼起来的字符串上找子串
    (前一个目录名的结尾加上下一个目录名的开头, 拼出一个并不存在的名字)."""
    if not file_path:
        return ()
    return tuple(key for part in re.split(r"[\\/]+", file_path) if (key := norm(part)))


def _clue_min_chars(key: str) -> int:
    return KANA_CLUE_MIN_CHARS if _KANA_ONLY.fullmatch(key) else CLUE_MIN_CHARS


def names_clue(
    names: Iterable[str | None], path_segments_: Sequence[str] | str, norm: Callable[[str | None], str] = norm_text
) -> bool:
    """规范化后的路径各段 (``path_segments``) 里, 某一段出现了 ``names`` 中某个名字 (规范化后至少 3 个字符, 纯假名的至少 4 个).
    只认候选自己页面 / 库里写着的名字 (片商、厂牌、系列、演员, 含站点给的另一种写法如罗马字), 不从路径里反推片商."""
    segments = (path_segments_,) if isinstance(path_segments_, str) else tuple(path_segments_)
    if not any(segments):
        return False
    return any(
        len(key := norm(name)) >= _clue_min_chars(key) and any(key in segment for segment in segments)
        for name in names
        if name
    )


def path_clue(
    meta: MediaMetadata, path_segments_: Sequence[str] | str, norm: Callable[[str | None], str] = norm_text
) -> bool:
    """文件名 / 目录名里有这部片的片商、发行商、系列或演员名 (规范化后, 单个目录名 / 文件名里出现; 至少 3 个字符的名字才算, 纯假名的至少 4 个)."""
    return names_clue([meta.studio, meta.publisher, meta.series, *(a.name for a in meta.actors)], path_segments_, norm)


_PATH_YEAR = re.compile(r"(?<!\d)(19[5-9]\d|20\d\d)(?!\d)")


def path_years(file_path: str | None) -> frozenset[int]:
    """文件名 / 目录名里前后不是数字的 4 位年份 (1950~2099); ``2019-06-07`` / ``(2019)`` / ``2019年`` 都算, ``ABC-12019`` 一类不算."""
    return frozenset(int(m.group(1)) for m in _PATH_YEAR.finditer(file_path or ""))


def year_clue(years: Iterable[int], file_path: str | None) -> bool:
    """候选的发行年份之一出现在文件名 / 目录名里."""
    found = path_years(file_path)
    return bool(found) and any(y in found for y in years)


def hint_supports(meta: MediaMetadata, hint: SearchHint | None) -> bool:
    return hint is not None and hint_matches(meta, hint)
