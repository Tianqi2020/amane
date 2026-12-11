"""站级身份核对: 各站之间互相核对「是不是同一部片」, 把认错片的站排除在取值之外.

聚合把类型路由里的站全部查一遍, 某站把同番号的另一部片认成了这部时, 它的值会混进来.
本模块纯函数 (不读配置与数据库): 每对站比日期 / 时长 / 演员 / 标题四个维度, 按「同一片」边并查集分群,
站数最多的群为主群 (并列取含路由最靠前站的群), 与主群多数成员判为「不同片」的站被排除.
旧 NFO (``local_nfo``) 不参与站与站之间的比对: 它与网上的核对由旧 NFO 导入流程负责.

独立来源按站点组 (``actor_merge.site_group``) 计: dmm 与 r18dev 数据同源算一组, 权威站之间互相「确认」必须来自不同的组;
只有一组权威站时它们合起来是单锚, 适用「单锚 + 聚合站扎堆」的保险.
"""

import dataclasses
import re
import unicodedata
from collections.abc import Callable, Collection, Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import date
from enum import StrEnum
from typing import Any

from ..crawlers.models import MediaMetadata
from ..enums import ActorGender, SiteName
from .actor_merge import site_group
from .reconcile import norm_text

DATE_AGREE_DAYS = 60
"""任一对日期相差不超过它算一致 (实体版与配信日常差几周)."""
DATE_CONFLICT_DAYS = 180
"""所有日期组合都超过它才算冲突."""
RUNTIME_TOLERANCE_MINUTES = 10
RUNTIME_TOLERANCE_RATIO = 0.1
"""时长差不超过 max(10 分钟, 较大值的 10%) 算一致."""
KANA_MIN_RATIO = 0.2
"""标题里假名至少占这么多非空白字符才参与比对 (中文标题不比)."""
TITLE_AGREE_DICE = 0.5
TITLE_CONFLICT_DICE = 0.15
TITLE_CONTAINMENT_MIN_CHARS = 4

MIN_AGREE_FOR_SAME = 2
MIN_CONFLICT_FOR_DIFFERENT = 2

LOCAL_NFO = str(SiteName.LOCAL_NFO)

AUTHORITATIVE_SITES: frozenset[str] = frozenset(
    str(site)
    for site in (
        # 有码: 片商 / 发行方自己的数据, 或它的直接镜像.
        SiteName.DMM,  # FANZA: 绝大多数片商的官方发行 / 配信平台, 番号与片名由发行方登记.
        SiteName.R18DEV,  # DMM 数据的镜像, 内容随 DMM.
        SiteName.OFFICIAL,  # 片商官网 (按番号前缀路由).
        SiteName.MGSTAGE,  # MGS 动画: 发行方自营平台.
        SiteName.PRESTIGE,  # Prestige 官网: 逐档用剥离前缀后的品番核对, 不取首条, 确认的是这个番号.
        # 不收: giga (搜索取首条结果不核对品番)、faleno / dahlia 与各新增片商官网 (按番号前缀路由, 前缀按 80% 口径,
        # 同号撞片时会返回自家另一部), 这些站只能算「出品方数据」, 不能当锚.
        # 无码 / 素人: 站点本身就是出品方.
        # 番号格式在家族内不撞号的才算: caribbeancom 是「六位-三位」(连字符), 与 d2pass 系的下划线格式不同;
        # 10musume 序号恒两位, 与三位序号的站不相交. 1pondo / pacopacomama / muramura 同是「六位_三位」(muramura 还有
        # 四位), 同一个番号在它们之间常是不同的片, 不算权威, 与聚合站一起按多数投票.
        SiteName.CARIBBEANCOM,
        SiteName.TENMUSUME,
        SiteName.HEYZO,
        SiteName.FC2,
        SiteName.KIN8,
        SiteName.C0930,
        SiteName.H0930,
        SiteName.H4610,
    )
)
"""权威来源: 片商 / 发行方自己的数据. 聚合 / 索引站 (javbus、javdb、javlibrary、avbase、airav、jav321、
freejavbt、xcity、getchu 等) 靠人工或抓取收录, 可能把同番号的另一部片认成这部, 不算. 
有权威来源有结果时它们定主群, 聚合站与之冲突才会被确定排除."""

SAME_FORMAT_SITES: frozenset[str] = frozenset(
    str(site) for site in (SiteName.ONEPONDO, SiteName.PACOPACOMAMA, SiteName.MURAMURA)
)
"""番号格式相同、同一个番号常对应不同片的无码站 (「六位_三位」): 不当作路由第一站来保护."""

NO_PROTECTED_SITE = ""
"""``first_site`` 取它表示没有可保护的站: 多数群严格大于其它群就排除少数, 平票只记存疑."""


def protected_first_site(views: Sequence[SiteView], is_prefix_routed: Callable[[str], bool]) -> str:
    """站级核对里受保护的「路由第一站」(它的结论不会因少数服从多数被排掉).

    有权威来源有结果时取其中路由最靠前的; 没有时取路由里第一个既不是按番号前缀路由的专属站 (``is_prefix_routed``)、
    也不是同格式撞号站 (``SAME_FORMAT_SITES``) 的有结果站; 都没有返回 ``NO_PROTECTED_SITE``.
    """
    for v in views:
        if v.site in AUTHORITATIVE_SITES:
            return v.site
    for v in views:
        if v.site not in SAME_FORMAT_SITES and not is_prefix_routed(v.site):
            return v.site
    return NO_PROTECTED_SITE


_BRACKETS = re.compile(r"\([^)]*\)")
_NUMBER_PREFIX = re.compile(r"^\s*\d{0,4}[a-z]{1,10}[-_]?\d{1,6}(?![a-z0-9])\s*")


class Dimension(StrEnum):
    DATE = "date"
    RUNTIME = "runtime"
    ACTORS = "actors"
    TITLE = "title"


class Relation(StrEnum):
    SAME = "same"
    DIFFERENT = "different"
    UNSURE = "unsure"


DIMENSION_FIELD: dict[Dimension, str] = {
    Dimension.DATE: "release",
    Dimension.RUNTIME: "runtime",
    Dimension.ACTORS: "actors",
    Dimension.TITLE: "title",
}
"""比对维度对应的元数据字段名 (身份待审的差异行用它)."""


def norm_person_name(name: str) -> str:
    """演员名比对键: NFKC、去括号及其中的别名、去空白."""
    text = unicodedata.normalize("NFKC", name)
    text = _BRACKETS.sub("", text)
    return norm_text(text)


def parse_date(value: str | None) -> date | None:
    if not value:
        return None
    try:
        return date.fromisoformat(value.replace("/", "-")[:10])
    except ValueError:
        return None


def _is_kana(ch: str) -> bool:
    return "぀" <= ch <= "ヿ"


def _title_core(title: str | None, actors: Sequence[str]) -> tuple[str, bool]:
    """去掉开头番号与末尾演员名后的归一标题, 以及它是否含足够假名 (不够则不参与比对)."""
    if not title:
        return "", False
    text = unicodedata.normalize("NFKC", title).casefold()
    text = _NUMBER_PREFIX.sub("", text, count=1)
    core = norm_text(text)
    names = sorted({n for n in (norm_person_name(a) for a in actors) if n}, key=len, reverse=True)
    stripped = True
    while stripped and core:
        stripped = False
        for name in names:
            if core.endswith(name) and len(core) > len(name):
                core = core.removesuffix(name)
                stripped = True
    visible = [ch for ch in core if not ch.isspace()]
    kana_ok = bool(visible) and sum(1 for ch in visible if _is_kana(ch)) / len(visible) >= KANA_MIN_RATIO
    return core, kana_ok


@dataclass(frozen=True)
class SiteView:
    """一个站参与核对的取值 (同站多个语言节点合并, 取任一有值的)."""

    site: str
    dates: tuple[date, ...] = ()
    runtime: int | None = None
    actors: frozenset[str] = frozenset()
    male_actors: frozenset[str] = frozenset()
    """``actors`` 里被标成男优的名字 (比对键); 兜底来源核对时男优不参与演员维度."""
    title_core: str = ""
    title_comparable: bool = False
    # 展示用原值 (身份待审的差异行).
    release_text: str | None = None
    title_text: str | None = None
    actor_names: tuple[str, ...] = ()


def _kana_count(text: str) -> int:
    return sum(1 for ch in text if _is_kana(ch))


def build_views(items: Iterable[tuple[str, MediaMetadata | None]]) -> list[SiteView]:
    """``items`` 是 (站名, 结果) 按路由顺序; None 与旧 NFO 跳过, 同站的多个节点合并, 视图顺序按站首次出现.

    多语言节点: 日期与演员取各节点的并集 (中文节点常是译名或罗马音, 单取一个会把同一部片比成冲突),
    标题取假名最多的节点 (日文原题最适合比对), 时长取第一个有值的.
    """
    merged: dict[str, dict[str, Any]] = {}
    for site, meta in items:
        if meta is None or site == LOCAL_NFO:
            continue
        acc = merged.setdefault(
            site, {"dates": [], "runtime": None, "actors": {}, "males": set(), "titles": [], "release_text": None}
        )
        for value in (meta.release_physical, meta.release_digital, meta.release):
            parsed = parse_date(value)
            if parsed is not None and parsed not in acc["dates"]:
                acc["dates"].append(parsed)
        if acc["release_text"] is None:
            acc["release_text"] = meta.release_physical or meta.release_digital or meta.release
        if acc["runtime"] is None and meta.runtime:
            acc["runtime"] = meta.runtime
        for actor in meta.actors:
            if actor.name:
                key = norm_person_name(actor.name)
                acc["actors"].setdefault(key, actor.name)
                if actor.gender == ActorGender.MALE:
                    acc["males"].add(key)
        if meta.title:
            acc["titles"].append(meta.title)
    views: list[SiteView] = []
    for site, acc in merged.items():
        title = max(acc["titles"], key=_kana_count, default=None)
        names = [name for key, name in acc["actors"].items() if key]
        core, ok = _title_core(title, names)
        views.append(
            SiteView(
                site=site,
                dates=tuple(acc["dates"]),
                runtime=acc["runtime"],
                actors=frozenset(key for key in acc["actors"] if key),
                male_actors=frozenset(key for key in acc["males"] if key),
                title_core=core,
                title_comparable=ok,
                release_text=acc["release_text"],
                title_text=title,
                actor_names=tuple(names),
            )
        )
    return views


@dataclass(frozen=True)
class PairComparison:
    a: str
    b: str
    agree: tuple[Dimension, ...]
    conflict: tuple[Dimension, ...]

    @property
    def relation(self) -> Relation:
        if len(self.conflict) >= MIN_CONFLICT_FOR_DIFFERENT:
            return Relation.DIFFERENT
        if len(self.agree) >= MIN_AGREE_FOR_SAME and not self.conflict:
            return Relation.SAME
        return Relation.UNSURE


def _bigrams(text: str) -> set[str]:
    return {text[i : i + 2] for i in range(len(text) - 1)}


def _compare_dates(a: SiteView, b: SiteView) -> bool | None:
    """True 一致, False 冲突, None 中性或缺值."""
    if not a.dates or not b.dates:
        return None
    gaps = [abs((x - y).days) for x in a.dates for y in b.dates]
    if min(gaps) <= DATE_AGREE_DAYS:
        return True
    if min(gaps) > DATE_CONFLICT_DAYS:
        return False
    return None


def _compare_runtime(a: SiteView, b: SiteView) -> bool | None:
    if a.runtime is None or b.runtime is None:
        return None
    gap = abs(a.runtime - b.runtime)
    return gap <= max(RUNTIME_TOLERANCE_MINUTES, max(a.runtime, b.runtime) * RUNTIME_TOLERANCE_RATIO)


def _compare_actors(a: SiteView, b: SiteView) -> bool | None:
    if not a.actors or not b.actors:
        return None
    return bool(a.actors & b.actors)


def _compare_title(a: SiteView, b: SiteView) -> bool | None:
    if not (a.title_comparable and b.title_comparable):
        return None
    x, y = a.title_core, b.title_core
    shorter = min(len(x), len(y))
    if shorter >= TITLE_CONTAINMENT_MIN_CHARS and (x in y or y in x):
        return True
    gx, gy = _bigrams(x), _bigrams(y)
    if not gx or not gy:
        return True if x == y else None
    dice = 2 * len(gx & gy) / (len(gx) + len(gy))
    if dice >= TITLE_AGREE_DICE:
        return True
    if dice < TITLE_CONFLICT_DICE:
        return False
    return None


_COMPARERS = (
    (Dimension.DATE, _compare_dates),
    (Dimension.RUNTIME, _compare_runtime),
    (Dimension.ACTORS, _compare_actors),
    (Dimension.TITLE, _compare_title),
)


def compare_views(a: SiteView, b: SiteView) -> PairComparison:
    agree: list[Dimension] = []
    conflict: list[Dimension] = []
    for dim, fn in _COMPARERS:
        verdict = fn(a, b)
        if verdict is True:
            agree.append(dim)
        elif verdict is False:
            conflict.append(dim)
    return PairComparison(a.site, b.site, tuple(agree), tuple(conflict))


#: 兜底放行取得的结果记成存疑时用的维度名 (``SiteExclusion.dimensions``): 该站按番号前缀本应跳过, 没有别的来源印证.
FALLBACK_DIMENSION = "fallback_route"


@dataclass
class SiteExclusion:
    """与主群 (多数 / 权威来源) 不是同一部的站: 冲突在哪些维度、与哪些站冲突.

    ``needs_review`` 为真表示只是存疑 (没有足够把握排除): 取值照旧, 只记身份待审; 为假才是确定排除.
    """

    site: str
    main_sites: list[str]
    conflicts_with: list[str]
    dimensions: list[str]
    comparisons: dict[str, dict[str, list[str]]]
    """主群成员 -> {"agree": [...], "conflict": [...]}, 只含能比出结果的成员."""
    differences: list[dict[str, Any]]
    """身份待审的差异行: ``nfo`` 是主群取值, ``online`` 是该站取值."""
    needs_review: bool = False
    cache_keys: list[str] = field(default_factory=list)
    """被排除的节点 (站 + 语言), 由引擎填入."""

    def to_dict(self) -> dict[str, Any]:
        return {
            "site": self.site,
            "cache_keys": list(self.cache_keys),
            "main_sites": list(self.main_sites),
            "conflicts_with": list(self.conflicts_with),
            "dimensions": list(self.dimensions),
            "comparisons": {k: {kk: list(vv) for kk, vv in v.items()} for k, v in self.comparisons.items()},
            "differences": [dict(d) for d in self.differences],
            "needs_review": self.needs_review,
        }


@dataclass
class Judgement:
    main: tuple[str, ...]
    excluded: dict[str, SiteExclusion]
    """确定排除的站 (取值与 raw 都不含它)."""
    disputed: dict[str, SiteExclusion] = field(default_factory=dict)
    """存疑的站: 平票 / 权威来源之间冲突 / 会排掉路由第一站. 不排除, 只记身份待审."""
    settled: bool = True
    """主群是否已定; 未定时第二段新站不再做排除."""
    deferred: dict[str, SiteExclusion] = field(default_factory=dict)
    """推迟确定排除的站 (单权威锚 + 聚合站扎堆): 已记成存疑, 第二段若有权威站与锚判为同一片, 再改成确定排除."""


def _display_value(view: SiteView, dim: Dimension) -> Any:
    match dim:
        case Dimension.DATE:
            return view.release_text
        case Dimension.RUNTIME:
            return view.runtime
        case Dimension.ACTORS:
            return list(view.actor_names) or None
        case Dimension.TITLE:
            return view.title_text


def _build(
    view: SiteView,
    refs: Sequence[SiteView],
    pairs: Sequence[tuple[SiteView, PairComparison]],
    different: Sequence[tuple[SiteView, PairComparison]],
    *,
    needs_review: bool,
) -> SiteExclusion:
    dims = [dim for dim, _ in _COMPARERS if any(dim in p.conflict for _, p in different)]
    differences: list[dict[str, Any]] = []
    for dim in dims:
        online = _display_value(view, dim)
        main_value = next((v for m, _ in different if (v := _display_value(m, dim)) is not None), None)
        differences.append({"field": DIMENSION_FIELD[dim], "nfo": main_value, "online": online, "site": view.site})
    return SiteExclusion(
        site=view.site,
        main_sites=[m.site for m in refs],
        conflicts_with=[m.site for m, _ in different],
        dimensions=[str(d) for d in dims],
        comparisons={
            m.site: {"agree": [str(d) for d in p.agree], "conflict": [str(d) for d in p.conflict]}
            for m, p in pairs
            if p.agree or p.conflict
        },
        differences=differences,
        needs_review=needs_review,
    )


def _candidate(
    view: SiteView, main_views: Sequence[SiteView], anchors: Collection[str] | None = None
) -> SiteExclusion | None:
    """该站是否该被排除: 判为「不同片」的主群成员数 >= max(1, 能与它比出数据的主群成员数的一半);
    有权威锚 (``anchors`` 非 None) 时至少要与一个锚判为不同片."""
    pairs = [(m, compare_views(m, view)) for m in main_views]
    different = [(m, p) for m, p in pairs if p.relation is Relation.DIFFERENT]
    with_data = [1 for _, p in pairs if p.agree or p.conflict]
    if not different or len(different) * 2 < len(with_data):
        return None
    if anchors is not None and not any(m.site in anchors for m, _ in different):
        return None
    return _build(view, main_views, pairs, different, needs_review=False)


def _as_dispute(exclusion: SiteExclusion) -> SiteExclusion:
    exclusion.needs_review = True
    return exclusion


def judge_sites(views: Sequence[SiteView], first_site: str | None = None) -> Judgement:
    """对一批站做完整核对.

    - 有权威来源: 权威之间彼此一致 (或比不出) 时它们 (加上与之同一片的聚合站) 为主群, 与权威判为不同片的聚合站
      确定排除; 权威之间判为不同片时不排除任何站, 只记存疑.
    - 没有权威来源: 多数群严格大于其它群、且不会排掉受保护的站 (``first_site``, 见 ``protected_first_site``; 默认
      ``views`` 的第一个; ``NO_PROTECTED_SITE`` 表示没有) 才排除少数站; 平票或会排掉受保护的站时不排除, 只记存疑.
    """
    if not views:
        return Judgement(main=(), excluded={})
    order = {v.site: i for i, v in enumerate(views)}
    first = first_site if first_site is not None else views[0].site
    auth = [v for v in views if v.site in AUTHORITATIVE_SITES]

    if auth:
        disputed: dict[str, SiteExclusion] = {}
        for i, v in enumerate(auth):
            pairs = [(m, compare_views(m, v)) for m in auth[:i]]
            different = [(m, p) for m, p in pairs if p.relation is Relation.DIFFERENT]
            if different:
                disputed[v.site] = _build(v, auth[:i], pairs, different, needs_review=True)
        if disputed:
            return Judgement(main=(), excluded={}, disputed=disputed, settled=False)
        # 权威站之间能互相印证 (与另一个**不同站点组**的权威站同一片: dmm 与 r18dev 是同一份数据, 不算互证) 的才算「已确认」;
        # 只有一组权威站时它们合起来就是锚. 权威站之间比不出结论时, 谁也不能当锚: 聚合站只与已确认的权威站同一片才并入主群,
        # 也只有与已确认的锚判为不同片才会被排除, 否则宁可一个都不排.
        single_anchor = len({site_group(a.site) for a in auth}) == 1
        confirmed = (
            list(auth)
            if single_anchor
            else [
                a
                for a in auth
                if any(
                    compare_views(a, b).relation is Relation.SAME
                    for b in auth
                    if b is not a and site_group(b.site) != site_group(a.site)
                )
            ]
        )
        if not confirmed:
            return Judgement(main=tuple(a.site for a in auth), excluded={}, settled=False)
        anchors = {a.site for a in confirmed}
        main_views = list(auth)
        main_views.extend(
            v
            for v in views
            if v.site not in AUTHORITATIVE_SITES
            and any(compare_views(a, v).relation is Relation.SAME for a in confirmed)
        )
        main_views.sort(key=lambda m: order[m.site])
        main_sites = {m.site for m in main_views}
        by_site = {v.site: v for v in views}
        excluded: dict[str, SiteExclusion] = {}
        for v in views:
            if v.site in main_sites:
                continue
            cand = _candidate(v, main_views, anchors)
            if cand is not None:
                excluded[v.site] = cand
        disputed = {}
        deferred: dict[str, SiteExclusion] = {}
        if single_anchor:
            # 只有一组权威站作锚、而将被排除的聚合站有 >=2 个且彼此同一片: 更可能是锚自己认错了, 不排除, 只记存疑.
            for site in _same_film_clusters(excluded, by_site):
                deferred[site] = dataclasses.replace(excluded.pop(site))
                disputed[site] = _as_dispute(dataclasses.replace(deferred[site]))
        return Judgement(
            main=tuple(m.site for m in main_views),
            excluded=excluded,
            disputed=disputed,
            settled=not disputed,
            deferred=deferred,
        )

    parent = {v.site: v.site for v in views}

    def find(x: str) -> str:
        while parent[x] != x:
            parent[x] = parent[parent[x]]
            x = parent[x]
        return x

    for i, a in enumerate(views):
        for b in views[i + 1 :]:
            if compare_views(a, b).relation is Relation.SAME:
                parent[find(a.site)] = find(b.site)
    groups: dict[str, list[str]] = {}
    for v in views:
        groups.setdefault(find(v.site), []).append(v.site)
    ranked = sorted(groups.values(), key=lambda g: (-len(g), order[g[0]]))
    strict = len(ranked) == 1 or len(ranked[0]) > len(ranked[1])
    # 平票时以受保护的站所在的群为参照; 没有受保护的站就以最大群为参照 (下面平票不会排除任何站).
    main_sites_list = ranked[0] if strict or first not in parent else groups[find(first)]
    by_site = {v.site: v for v in views}
    main_views = [by_site[s] for s in main_sites_list]
    candidates: dict[str, SiteExclusion] = {}
    for v in views:
        if v.site in main_sites_list:
            continue
        cand = _candidate(v, main_views)
        if cand is not None:
            candidates[v.site] = cand
    if strict and first not in candidates:
        return Judgement(main=tuple(main_sites_list), excluded=candidates)
    return Judgement(
        main=(),
        excluded={},
        disputed={site: _as_dispute(c) for site, c in candidates.items()},
        settled=False,
    )


def judge_new_sites(
    new_views: Sequence[SiteView], main_views: Sequence[SiteView], first_site: str | None = None
) -> tuple[dict[str, SiteExclusion], dict[str, SiteExclusion]]:
    """第二段新增的站: 各自与第一段已定的主群比, 不改主群. 返回 (确定排除, 存疑).

    有权威锚时与第一段同口径; 没有权威锚时只有主群不止一站且新站不是路由第一站才排除, 否则只记存疑.
    权威来源的新站永不排除, 与主群判为不同片只记存疑.
    """
    if not main_views:
        j = judge_sites(new_views, first_site)
        return j.excluded, j.disputed
    anchors = {m.site for m in main_views if m.site in AUTHORITATIVE_SITES}
    cands: dict[str, SiteExclusion] = {}
    for v in new_views:
        if any(v.site == m.site for m in main_views):
            continue
        cand = _candidate(v, main_views, None if v.site in AUTHORITATIVE_SITES or not anchors else anchors)
        if cand is not None:
            cands[v.site] = cand
    excluded: dict[str, SiteExclusion] = {}
    disputed: dict[str, SiteExclusion] = {}
    clustered = (
        _same_film_clusters(cands, {v.site: v for v in new_views})
        if len({site_group(a) for a in anchors}) == 1
        else set()
    )
    for site, cand in cands.items():
        if site in AUTHORITATIVE_SITES or site in clustered:
            disputed[site] = _as_dispute(cand)
        elif anchors or (len(main_views) > 1 and site != first_site):
            excluded[site] = cand
        else:
            disputed[site] = _as_dispute(cand)
    return excluded, disputed


def _same_film_clusters(cands: Mapping[str, SiteExclusion], views: Mapping[str, SiteView]) -> set[str]:
    """待排除的站里, 与另一个**不同站点组**的待排除站判为「同一片」的那些 (同组的站数据同源, 不算扎堆)."""
    out: set[str] = set()
    sites = list(cands)
    for i, a in enumerate(sites):
        for b in sites[i + 1 :]:
            if site_group(a) != site_group(b) and compare_views(views[a], views[b]).relation is Relation.SAME:
                out.update((a, b))
    return out


def exclusions_by_key(
    exclusions: Mapping[str, SiteExclusion], nodes: Iterable[tuple[str, str]]
) -> dict[str, SiteExclusion]:
    """把按站的排除展开成按节点 (cache_key): ``nodes`` 是 (站名, cache_key)."""
    out: dict[str, SiteExclusion] = {}
    for site, key in nodes:
        exclusion = exclusions.get(site)
        if exclusion is None:
            continue
        if key not in exclusion.cache_keys:
            exclusion.cache_keys.append(key)
        out[key] = exclusion
    return out
