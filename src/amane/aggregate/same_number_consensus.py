"""(fork) 同号多部片的跨站一致性核对.

站点自己挑同号的哪一部时只看得到本站的商品: ABF-083 的 2024 年那部在 DMM 与 r18.dev 只有 120 分的版本, 在 MGS 却有 150 分的加长版
(文件 153.3 分就是它), 两站按片长只会选 150 分的 2015 年旧片. 这里在各站都取到之后, 把「这部片在各站的版本」合起来看:

- 按站与站之间的比对 (``compare_views``) 把各站的结果聚成片 (同一部片的几个商品在一起);
- 片里任何一个站的片长与文件吻合, 这部片就与文件对得上 (片长看整部片, 不只看某个站的商品);
- 对得上文件的片只有一部: 不动 (文件时长初筛与站级核对已能处理);
- 对得上的不止一部 (片长打平): 看谁被更多**独立站点组** (``site_group``) 列出, 严格多的那部胜出, 站点按它重取; 同样多就不定,
  交给原有的冲突审核, 不硬选. 文件名 / 目录名线索与旧 NFO 都不参与 (它们是旧软件按旧刮削结果起的名).

纯函数, 只做判定; 重取与重判在 ``engine`` 里.
"""

from __future__ import annotations

from collections import Counter
from collections.abc import Callable, Generator, Mapping, Sequence
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from typing import Any

from ..crawlers.hint import release_years
from ..crawlers.models import FileDuration, MediaMetadata, SearchHint
from ..crawlers.same_number import clearly_closer
from .actor_merge import site_group
from .identity import Dimension, DurationRelation, Relation, SiteView, compare_views, duration_relation


@dataclass(frozen=True)
class Consensus:
    """一次一致性核对的结论."""

    winner: tuple[str, ...]
    """胜出的那部片里的站."""
    losers: tuple[str, ...]
    """与胜出的片判为不同片的站 (没有任何一个站与胜出的片同一部)."""
    groups: dict[str, int]
    """每部对得上文件的片 (用它排最前的站标记) 的独立站点组数."""


def _same_film(a: SiteView, b: SiteView) -> bool:
    """同一部片: 站与站之间判为同一部; 或只有片长不同 (同一部片的配信 / 通販 / MGS 加长版片长本来就不一样), 日期与演员都对得上."""
    pair = compare_views(a, b)
    if pair.relation is Relation.SAME:
        return True
    return (
        pair.relation is Relation.UNSURE
        and pair.conflict == (Dimension.RUNTIME,)
        and Dimension.DATE in pair.agree
        and Dimension.ACTORS in pair.agree
    )


def _clusters(views: Sequence[SiteView]) -> list[list[SiteView]]:
    parent = {v.site: v.site for v in views}

    def find(x: str) -> str:
        while parent[x] != x:
            parent[x] = parent[parent[x]]
            x = parent[x]
        return x

    for i, a in enumerate(views):
        for b in views[i + 1 :]:
            if _same_film(a, b):
                parent[find(a.site)] = find(b.site)
    out: dict[str, list[SiteView]] = {}
    for v in views:
        out.setdefault(find(v.site), []).append(v)
    return list(out.values())


def _different(a: Sequence[SiteView], b: Sequence[SiteView]) -> bool:
    """两部片的站之间至少有一对判为不同片、且没有一对判为同一部."""
    relations = {compare_views(x, y).relation for x in a for y in b}
    return Relation.DIFFERENT in relations and Relation.SAME not in relations


def _best_runtime(cluster: Sequence[SiteView], fd: FileDuration) -> int | None:
    """这部片在各站的片长里与文件最接近的那个 (分钟)."""
    runtimes = [v.runtime for v in cluster if v.runtime and v.runtime > 0]
    return min(runtimes, key=lambda r: abs(r * 60 - fd.seconds), default=None)


def judge_consensus(views: Sequence[SiteView], fd: FileDuration) -> Consensus | None:
    """片长打平的几部片里按独立站点组数选出胜出的那部; 没有打平、片长分得开、或平票、或没有严格多数时为 ``None``."""
    clusters = _clusters(views)
    if len(clusters) < 2:
        return None
    matched = [c for c in clusters if any(duration_relation(fd, v.runtime) is DurationRelation.MATCH for v in c)]
    if len(matched) < 2:
        return None
    # (fork) 片长分得开就不按站点数定 (BUG-022 / BUG-023 / MDTM-003): 某部片的最佳片长比其余的明显更近 (口径同 ``clearly_closer``)
    # 时, 文件时长已经指向它, 交原有的片长初筛; 只有各部片的最佳片长彼此分不开时才看独立站点组数.
    best_runtime = {id(c): _best_runtime(c, fd) for c in matched}
    for c in matched:
        others = [best_runtime[id(o)] for o in matched if o is not c]
        if clearly_closer(fd, best_runtime[id(c)], others):
            return None
    count = {id(c): len({site_group(v.site) for v in c}) for c in matched}
    best = max(matched, key=lambda c: count[id(c)])
    rivals = [c for c in matched if c is not best and _different(best, c)]
    if not rivals or any(count[id(c)] >= count[id(best)] for c in rivals):
        return None
    losers = [v.site for c in clusters if c is not best and _different(best, c) for v in c]
    return Consensus(
        winner=tuple(v.site for v in best),
        losers=tuple(losers),
        groups={",".join(v.site for v in c): count[id(c)] for c in matched},
    )


#: 缓存里的片长与文件差不超过这么多分钟就算「能证明」文件是这个版本 (超出时, 文件可能是别的版本, 如 MGS 限定特典 / 加长版).
RUNTIME_PROOF_MINUTES = 5


def unproven_missing_sites(
    fd: FileDuration | None, runtimes: Sequence[int | None], missing: Sequence[str]
) -> list[str]:
    """缓存里没有快照的权威站里, 哪些要列入「需要定向重刮」: 有文件时长、缓存里已取到的站的片长都与文件差了 ``RUNTIME_PROOF_MINUTES``
    分钟以上 (没有任何站能证明文件的版本), 而这些权威站的快照缺着 — 文件的版本只有它们 (MGS 加长版 / 限定特典等商品) 才可能证明.
    缓存里一个片长都没有时不判 (那是整部没取到, 不是这里的事)."""
    if fd is None or fd.seconds <= 0 or not missing:
        return []
    known = [r for r in runtimes if r and r > 0]
    if not known or any(abs(r * 60 - fd.seconds) <= RUNTIME_PROOF_MINUTES * 60 for r in known):
        return []
    return list(missing)


def consensus_hint(metas: Sequence[MediaMetadata]) -> SearchHint | None:
    """胜出的片在各站的结果合成的线索 (年份、片商、演员、标题取多数 / 并集), ``decisive`` 为真."""
    years = Counter(min(ys) for m in metas if (ys := release_years(m)))
    studios = Counter(m.studio for m in metas if m.studio)
    publishers = Counter(m.publisher for m in metas if m.publisher)
    actors = tuple(dict.fromkeys(a.name for m in metas for a in m.actors if a.name))
    title = next((m.title for m in metas if m.title), None)
    hint = SearchHint(
        year=years.most_common(1)[0][0] if years else None,
        studio=studios.most_common(1)[0][0] if studios else None,
        publisher=publishers.most_common(1)[0][0] if publishers else None,
        actors=actors,
        title=title,
        decisive=True,
    )
    return None if hint.is_empty else hint


def refetch_sites(consensus: Consensus, picks_by_evidence: Callable[[str], bool]) -> list[str]:
    """要按胜出的片重取的站: 输的一边里能按证据挑同号哪一部的来源."""
    return [site for site in consensus.losers if picks_by_evidence(site)]


@dataclass(frozen=True)
class DeferredRefetch:
    """一个因只读缓存而没重取的站: 胜出的那部片里的站, 以及胜出那部片的线索 (定向重刮第一次请求就带上)."""

    winner: tuple[str, ...]
    hint: dict[str, Any] | None = None


_DEFERRED: ContextVar[dict[str, DeferredRefetch] | None] = ContextVar("same_number_refetch_deferred", default=None)


def hint_to_dict(hint: SearchHint) -> dict[str, Any]:
    """线索转成可存进重算结果 / 任务载荷的字典 (只含有值的项)."""
    out: dict[str, Any] = {}
    if hint.year is not None:
        out["year"] = hint.year
    for key in ("studio", "publisher", "title"):
        if value := getattr(hint, key):
            out[key] = value
    if hint.actors:
        out["actors"] = list(hint.actors)
    return out


def hint_from_dict(data: Mapping[str, Any] | None) -> SearchHint | None:
    """``hint_to_dict`` 的逆: 还原成「胜出那部片」的决定性线索; 没有可用项为 ``None``."""
    if not data:
        return None
    year = data.get("year")
    hint = SearchHint(
        year=year if isinstance(year, int) else None,
        studio=data.get("studio") or None,
        publisher=data.get("publisher") or None,
        actors=tuple(str(a) for a in data.get("actors") or ()),
        title=data.get("title") or None,
        decisive=True,
    )
    return None if hint.is_empty else hint


@contextmanager
def refetch_deferred_scope() -> Generator[dict[str, DeferredRefetch]]:
    """块内 (含其中创建的任务) 因「这个站这次只读缓存、不能联网」而没做的一致性重取收进返回的表: 站名 -> 胜出的那部片里的站与线索.

    离线重算 / 离线采用 / 只补抓别的站时, 选错片的站不能带线索重取 (规矩: 离线只用缓存, 不联网); 这里记下「需要定向重刮」的站,
    由离线重算结果带出, 用户在项目里批量提交那些站的重刮 (``POST /api/recompute/rescrape``), 正常刮削时才联网重取."""
    notes: dict[str, DeferredRefetch] = {}
    token = _DEFERRED.set(notes)
    try:
        yield notes
    finally:
        _DEFERRED.reset(token)


def report_refetch_deferred(site: str, winner: Sequence[str], hint: SearchHint | None = None) -> None:
    """登记一个因只读缓存而没重取的站 (连同胜出那部片的线索); 不在 ``refetch_deferred_scope`` 里时什么也不做."""
    notes = _DEFERRED.get()
    if notes is not None:
        notes[site] = DeferredRefetch(tuple(winner), hint_to_dict(hint) if hint is not None else None)


def current_refetch_deferred() -> dict[str, list[str]]:
    """本次刮削里因只读缓存而没做一致性重取的站 (站名 -> 胜出的片里的站)."""
    return {site: list(note.winner) for site, note in (_DEFERRED.get() or {}).items()}


def current_refetch_hints() -> dict[str, dict[str, Any]]:
    """同上各站对应的胜出那部片的线索 (站名 -> ``hint_to_dict``); 没有线索的站不出现."""
    return {site: dict(note.hint) for site, note in (_DEFERRED.get() or {}).items() if note.hint}


__all__ = [
    "Consensus",
    "DeferredRefetch",
    "consensus_hint",
    "current_refetch_deferred",
    "current_refetch_hints",
    "hint_from_dict",
    "hint_to_dict",
    "judge_consensus",
    "refetch_deferred_scope",
    "refetch_sites",
    "report_refetch_deferred",
    "unproven_missing_sites",
]
