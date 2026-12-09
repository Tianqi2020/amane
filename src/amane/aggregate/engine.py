"""字段级多源聚合.

建图: ``compile_priority`` 给出各字段的站点顺序, ``site + lang`` 唯一确定一次获取的节点;
字段链是聚合真值, 单源字段取值顺序与多源字段拼接顺序都由它决定.
执行: 未声明依赖的节点并发请求, 声明 ``SourceTrait.NEEDS_PARTIAL`` 的来源在第二段并发请求;
段间把已定值的单源字段与第一段已抓到的图片地址交给第二段 (只读). 单源字段沿链取第一个非空值, 链上存在未处理节点时中断该字段.
不在 crawlers 映射中的站点标成已处理空结果, 不写入 failed / sites_queried, 也不调用 invoke_source.
"""

import asyncio
import copy
import unicodedata
from collections import defaultdict
from collections.abc import Callable, Collection, Coroutine, Mapping, Sequence
from dataclasses import dataclass
from dataclasses import field as _f
from typing import Any, Protocol

from structlog.contextvars import bind_contextvars

from ..config.manager import LANG_METADATA_FIELD_SET
from ..crawlers.models import FetchOptions, FilmActor, MediaMetadata, SearchQuery, normalize_score
from ..crawlers.site_roles import MULTI_LANGUAGE_SOURCE_IDS
from ..db.facet_rules import ResolvedField, RuleEntry, RulesByKind, resolve_field_value
from ..db.models import FacetKind
from ..enums import ActorGender, Language, MetadataField, SiteName
from ..observability import current, invoke_source
from ..parsing.actor_name import normalize_actor_name, split_actor_aliases
from ..utils.language import is_garbled, looks_chinese_not_japanese
from ..utils.text import normalize_long_text, strip_promo_boilerplate
from .models import AggregatedMetadata, AggregateResult, SourcedScore

type ProgressCallback = Callable[[int, int, str], Coroutine[Any, Any, None]]
# 按候选名取治理规则; 返回 None 表示没有可用的规则来源, 此时分类字段不折叠.
type RuleQuery = Mapping[FacetKind, Sequence[str]]
type LoadRules = Callable[[RuleQuery], Coroutine[Any, Any, RulesByKind | None]]
# 按名字查演员库里的实体 id (展示名或别名命中); 用来判断不同艺名是否同一人. 查不到的名字可以不出现在结果里.
type LoadActorIdentity = Callable[[Collection[str]], Coroutine[Any, Any, Mapping[str, frozenset[int]]]]

SCALAR_FIELDS: list[MetadataField] = [
    MetadataField.TITLE,
    MetadataField.ACTORS,
    MetadataField.TAGS,
    MetadataField.RELEASE,
    MetadataField.RUNTIME,
    MetadataField.DIRECTORS,
    MetadataField.SERIES,
    MetadataField.STUDIO,
    MetadataField.PUBLISHER,
    MetadataField.PLOT,
]

RAW_TO_DB_FIELD: dict[str, str] = {
    "extrafanart": "extrafanart_urls",
    "score": "scores",
    "external_id": "external_ids",
    "source_url": "source_urls",
}

SCALAR_FIELD_NAMES: frozenset[str] = frozenset(SCALAR_FIELDS)

# 受治理规则约束的分类字段; 顺序即候选名的收集顺序.
# 演员不在其中: 规则登记实体展示名而源站只给原始名, 解析要查别名表, 取值期不做折叠.
RULE_FIELD_KINDS: dict[MetadataField, FacetKind] = {
    MetadataField.DIRECTORS: FacetKind.DIRECTOR,
    MetadataField.TAGS: FacetKind.TAG,
    MetadataField.SERIES: FacetKind.SERIES,
    MetadataField.STUDIO: FacetKind.STUDIO,
    MetadataField.PUBLISHER: FacetKind.PUBLISHER,
}

FACET_RULE_FIELDS: tuple[MetadataField, ...] = tuple(RULE_FIELD_KINDS)


URL_FIELD_MAP: dict[MetadataField, str] = {
    MetadataField.POSTER_URLS: "poster_urls",
    MetadataField.THUMB_URLS: "thumb_urls",
    MetadataField.TRAILER_URLS: "trailer_urls",
}

ALL_FIELDS: list[MetadataField] = [
    *SCALAR_FIELDS,
    *URL_FIELD_MAP,
    MetadataField.EXTRAFANART,
    MetadataField.SCORE,
]

type SourceName = str | SiteName
type FieldPriority = Mapping[MetadataField, Sequence[SourceName]]
type FieldLanguage = Mapping[MetadataField, Language]
type SourceKey = str


def compile_priority(
    route: Sequence[SourceName],
    prefer: Mapping[MetadataField, Sequence[SourceName]],
    exclude: Mapping[MetadataField, Sequence[SourceName]] | None = None,
) -> defaultdict[MetadataField, list[str]]:
    """content_routes[type] 是资格真值: 链上只会出现 route 内的站.

    prefer 与 route 求交后前置, 其余 route 站点保序接上. exclude 从该字段链上剔除;
    同一站同时出现在 prefer 与 exclude 时以 exclude 为准. 未覆盖字段直接使用 route.
    """
    route_list = [str(site) for site in route]
    route_set = set(route_list)
    banned: dict[MetadataField, frozenset[str]] = {
        field: frozenset(str(site) for site in sites) for field, sites in (exclude or {}).items() if sites
    }

    def chain_for(preferred: Sequence[str], skip: frozenset[str]) -> list[str]:
        seen: set[str] = set()
        out: list[str] = []
        for site in preferred:
            if site in route_set and site not in seen and site not in skip:
                seen.add(site)
                out.append(site)
        for site in route_list:
            if site not in seen and site not in skip:
                seen.add(site)
                out.append(site)
        return out

    fields = set(prefer) | set(banned)
    overrides = {
        field: chain_for([str(site) for site in prefer.get(field, ())], banned.get(field, frozenset()))
        for field in fields
        if prefer.get(field) or field in banned
    }
    return defaultdict(lambda: list(route_list), overrides)


class CrawlerLike(Protocol):
    # 可选: 来源提供 ``accepts(query) -> bool`` 时, 引擎对返回 ``False`` 的番号跳过它 (片商专属站按番号前缀路由);
    # 没有该方法的来源 (插件等) 一律参与.
    async def fetch(self, query: SearchQuery, options: FetchOptions | None = None) -> MediaMetadata | None: ...


async def aggregate(
    query: SearchQuery,
    crawlers: Mapping[str, CrawlerLike],
    field_priority: FieldPriority,
    field_language: FieldLanguage | None = None,
    cache: Mapping[str, dict] | None = None,
    on_progress: ProgressCallback | None = None,
    multi_lang_sites: frozenset[SourceName] = MULTI_LANGUAGE_SOURCE_IDS,
    deferred_sites: frozenset[SourceName] = frozenset(),
    load_rules: LoadRules | None = None,
    load_actor_identity: LoadActorIdentity | None = None,
) -> AggregateResult:
    fl = field_language or {}
    snapshots = cache or {}

    graph = build_graph(field_priority, fl, multi_lang_sites=multi_lang_sites)
    current().debug("fetch graph built", graph=str(graph))
    state = await execute_graph(
        graph,
        crawlers,
        query,
        snapshots,
        on_progress=on_progress,
        deferred_sites=deferred_sites,
        load_rules=load_rules,
        load_actor_identity=load_actor_identity,
    )

    if not state.fetched:
        current().warning("no data fetched from any source")
        return AggregateResult(
            metadata=AggregatedMetadata(number=query.number),
            field_sources={},
            failed_sites=list(state.failed),
            sites_queried=state.sites_queried,
            raw={},
            log="",
        )

    raw: dict[str, dict] = {k: v.model_dump() for k, v in state.fetched.items() if v is not None}

    _sanitize_aggregated_lists(state.result)
    warnings = actor_completeness_warnings(raw)
    for text in warnings:
        current().warning("actors may be incomplete", number=query.number, detail=text)

    return AggregateResult(
        metadata=state.result,
        field_sources=state.result.field_sources,
        failed_sites=list(state.failed),
        sites_queried=state.sites_queried,
        raw=raw,
        log="\n".join(warnings),
        warnings=warnings,
    )


# javlibrary 每部最多只列 10 位演员 (实测 DAZD-323 实际 53 人、KWBD-446 实际 64 人, 页面没有「更多」); 恰为这个数时名单可能被站点截断.
JAVLIBRARY_ACTOR_DISPLAY_CAP = 10


def actor_completeness_warnings(raw: Mapping[str, Mapping[str, Any]]) -> list[str]:
    """各来源快照 (``raw``) 里只有 javlibrary 给出演员, 且恰为 10 人时, 返回「演员可能不全」提示, 否则空列表.

    链上排在 javlibrary 前后的 javbus / javdb 等来源本就已参与取值, 它们没给演员才会走到这里,
    所以这里只做标记, 不另发补查请求.
    """
    with_actors = {key: data.get("actors") or [] for key, data in raw.items() if data.get("actors")}
    if len(with_actors) != 1:
        return []
    ((key, actors),) = with_actors.items()
    if key.split(":", 1)[0] != str(SiteName.JAVLIBRARY) or len(actors) != JAVLIBRARY_ACTOR_DISPLAY_CAP:
        return []
    return [
        f"演员可能不全: 只有 {key} 给出演员且恰为 {JAVLIBRARY_ACTOR_DISPLAY_CAP} 人, 该站每部最多只列 {JAVLIBRARY_ACTOR_DISPLAY_CAP} 位"
    ]


def _resolved_scalar_count(result: AggregatedMetadata) -> int:
    return sum(1 for field in SCALAR_FIELDS if field in result.field_sources)


@dataclass
class ExecutionState:
    number: str

    fetched: dict[SourceKey, MediaMetadata | None] = _f(default_factory=dict)
    failed: list[SourceKey] = _f(default_factory=list)
    actor_identity: dict[str, frozenset[int]] = _f(default_factory=dict)
    """演员名 → 演员库里按展示名 / 别名命中的实体 id; 没有演员库的场合为空."""
    sites_queried: list[SourceKey] = _f(default_factory=list)
    result: AggregatedMetadata = _f(default_factory=lambda: AggregatedMetadata(number=""))

    def __post_init__(self):
        if not self.result.number:
            self.result = AggregatedMetadata(number=self.number)


async def execute_graph(
    graph: FetchGraph,
    crawlers: Mapping[str, CrawlerLike],
    query: SearchQuery,
    db_cache: Mapping[SourceKey, dict] | None = None,
    on_progress: ProgressCallback | None = None,
    deferred_sites: frozenset[SourceName] = frozenset(),
    load_rules: LoadRules | None = None,
    load_actor_identity: LoadActorIdentity | None = None,
) -> ExecutionState:
    """两段并发请求; 段间给声明来源注入已定值单源字段与第一段已抓到的图片地址, 全部结束后按字段链拼接多源字段."""
    snapshots = db_cache or {}
    state = ExecutionState(number=query.number)
    deferred = {str(site) for site in deferred_sites}
    field_total = len(SCALAR_FIELDS)

    # 禁用插件 / 未安装来源 / 构造失败不在 crawlers 中: 标成已处理空结果,
    # 不写入 failed / sites_queried, 也不调用 invoke_source (否则 KeyError → unexpected).
    for node in graph.nodes:
        if node.site not in crawlers:
            state.fetched[node.cache_key] = None

    available = [node for node in graph.nodes if node.site in crawlers]
    first = [node for node in available if node.site not in deferred]
    second = [node for node in available if node.site in deferred]
    current().debug(
        "fetch phases",
        first=[node.cache_key for node in first],
        second=[node.cache_key for node in second],
    )

    queried: set[tuple[FacetKind, str]] = set()
    await _fetch_phase(state, first, query, crawlers, snapshots, None)
    rules = await _load_rules(load_rules, graph, state, queried)
    await _load_actor_identity(load_actor_identity, graph, state)
    _resolve_scalars(graph, state, rules)
    await _report_progress(on_progress, state, first, field_total)

    if second:
        # 链上未执行的节点会中断对应字段, 第二段结果不会被段间解析抢先定值.
        partial = copy.deepcopy(state.result)
        # 段间图片地址只装配第一段节点: 第二段贡献尚未取得, 它在链上的位置也无从预知.
        _assemble_url_fields(graph, state.fetched, partial, cache_keys={node.cache_key for node in first})
        await _fetch_phase(state, second, query, crawlers, snapshots, partial)
        # 第二段新增的名字单独补查; 第一段已定值的字段不再取值, 不重复查.
        rules = await _load_rules(load_rules, graph, state, queried, base=rules)
        await _load_actor_identity(load_actor_identity, graph, state)
        _resolve_scalars(graph, state, rules)
        await _report_progress(on_progress, state, second, field_total)

    _assemble_aggregate_fields(graph, state)
    _fill_actor_genders(state.result, state.fetched)
    return state


def _drop_unrouted(
    state: ExecutionState,
    nodes: Sequence[FetchNode],
    query: SearchQuery,
    crawlers: Mapping[str, CrawlerLike],
    snapshots: Mapping[SourceKey, dict],
    partial_result: AggregatedMetadata | None,
) -> list[FetchNode]:
    """剔除按番号路由判定不该查的来源: 与「来源不可用」同样记成已处理的空结果, 不进 failed / sites_queried.

    已有该来源快照的节点照常复用, 不受路由影响.
    """
    routed_query = copy.copy(query)
    routed_query.partial_result = partial_result
    kept: list[FetchNode] = []
    for node in nodes:
        accepts = getattr(crawlers.get(node.site), "accepts", None)
        if accepts is None or node.cache_key in snapshots or accepts(routed_query):
            kept.append(node)
            continue
        state.fetched[node.cache_key] = None
        current().debug("source skipped by number routing", site=node.site, number=query.number)
    return kept


async def _fetch_phase(
    state: ExecutionState,
    nodes: Sequence[FetchNode],
    query: SearchQuery,
    crawlers: Mapping[str, CrawlerLike],
    snapshots: Mapping[SourceKey, dict],
    partial_result: AggregatedMetadata | None,
) -> None:
    nodes = _drop_unrouted(state, nodes, query, crawlers, snapshots, partial_result)
    if not nodes:
        return
    results = await asyncio.gather(*(_fetch_one(node, query, crawlers, snapshots, partial_result) for node in nodes))
    for node, data in results:
        cache_key = node.cache_key
        state.fetched[cache_key] = data
        state.sites_queried.append(cache_key)
        if data is None:
            state.failed.append(cache_key)


async def _load_actor_identity(load: LoadActorIdentity | None, graph: FetchGraph, state: ExecutionState) -> None:
    """把演员链上已取到的名字 (含括号别名拆出的各写法) 交给演员库查实体; 失败只记日志, 取值退回名字写法比较."""
    if load is None:
        return
    pieces: set[str] = set()
    for node in graph.field_chains[MetadataField.ACTORS]:
        data = state.fetched.get(node.cache_key)
        for item in data.actors if data is not None else ():
            canonical, aliases = split_actor_aliases(normalize_actor_name(item.name))
            pieces.update(piece for piece in (item.name, canonical, *aliases) if piece)
    pending = pieces - state.actor_identity.keys()
    if not pending:
        return
    try:
        found = await load(pending)
    except Exception:
        current().warning("actor identity lookup failed, comparing by name only")
        found = {}
    state.actor_identity.update({name: found.get(name, frozenset()) for name in pending})


async def _load_rules(
    load_rules: LoadRules | None,
    graph: FetchGraph,
    state: ExecutionState,
    queried: set[tuple[FacetKind, str]],
    base: RulesByKind | None = None,
) -> RulesByKind | None:
    """按本段已抓结果与未定值字段收集候选名, 一次取回规则; 没有候选名时不发查询.

    ``queried`` 记录已发出的名字, 与命中与否无关: 规则表里没有对应行的名字同样不再重查.
    两段的规则表经 ``base`` 合并成一份.
    """
    if load_rules is None:
        return None
    resolved = {field for field in FACET_RULE_FIELDS if field in state.result.field_sources}
    pending = _names_to_query(pending_rule_names(graph, state.fetched, resolved), queried)
    if not pending:
        return base
    for kind, found in pending.items():
        queried.update((kind, name) for name in found)
    fetched = await load_rules(pending)
    if fetched is None:
        return base
    if base is None:
        return fetched
    merged: dict[FacetKind, dict[str, RuleEntry]] = {kind: dict(rules) for kind, rules in base.items()}
    for kind, rules in fetched.items():
        merged.setdefault(kind, {}).update(rules)
    return merged


def _names_to_query(
    pending: Mapping[FacetKind, set[str]], queried: set[tuple[FacetKind, str]]
) -> dict[FacetKind, list[str]]:
    """去掉已查过的名字, 其余转成一次查询的候选; 空集的分组不查."""
    out: dict[FacetKind, list[str]] = {}
    for kind, found in pending.items():
        rest = sorted(name for name in found if (kind, name) not in queried)
        if rest:
            out[kind] = rest
    return out


async def _report_progress(
    on_progress: ProgressCallback | None,
    state: ExecutionState,
    nodes: Sequence[FetchNode],
    field_total: int,
) -> None:
    if on_progress is None or not nodes:
        return
    sites = ", ".join(node.cache_key for node in nodes)
    await on_progress(_resolved_scalar_count(state.result), field_total, sites)


def pending_rule_names(
    graph: FetchGraph,
    fetched: Mapping[SourceKey, MediaMetadata | None],
    resolved: Collection[MetadataField] = (),
) -> dict[FacetKind, set[str]]:
    """链上尚未定值的分类字段里, 已抓结果给出的候选名, 按分类分组.

    调用方据此一次查完确实会用到的规则; 已定值的字段不再取值, 它的名字也就不必查.
    """
    names: dict[FacetKind, set[str]] = {}
    for field in FACET_RULE_FIELDS:
        if field in resolved:
            continue
        kind = RULE_FIELD_KINDS[field]
        found = names.setdefault(kind, set())
        for node in graph.field_chains[field]:
            data = fetched.get(node.cache_key)
            if data is None:
                continue
            if field == MetadataField.DIRECTORS:
                found.update(data.directors)
            elif field == MetadataField.TAGS:
                found.update(data.tags)
            else:
                value = getattr(data, field, None)
                if value:
                    found.add(value)
    return {kind: found for kind, found in names.items() if found}


def _resolve_scalars(graph: FetchGraph, state: ExecutionState, rules: RulesByKind | None = None) -> None:
    """沿字段链取第一个非空值. 链上仍有未处理节点时中断该字段, 不取后面已返回的站.

    分类字段先按治理规则收敛再判空: 被剔除的取值不算命中, 继续下一个站;
    多值字段整份剔除后为空时同样回退, 部分保留照常采用.
    """
    applicable = rules or {}
    for field in SCALAR_FIELDS:
        if field in state.result.field_sources:
            if field == MetadataField.ACTORS:
                _resolve_actors(graph, state)
            continue
        # 严格判据拒掉的候选里排第一的; 链走完仍无合格候选时用它兜底, 不让字段落空.
        fallback: tuple[str, MediaMetadata] | None = None
        interrupted = False
        for node in graph.field_chains[field]:
            cache_key = node.cache_key
            if cache_key not in state.fetched:
                interrupted = True
                break
            data = state.fetched[cache_key]
            if data is None:
                continue
            if field not in FACET_RULE_FIELDS:
                value = getattr(data, field, None)
                if not value:
                    continue
                if _acceptable_text(field, value, graph.field_language, strict=True):
                    _fill_scalar(state.result, field, data, cache_key)
                    if field == MetadataField.ACTORS:
                        _resolve_actors(graph, state)
                    break
                if fallback is None and _acceptable_text(field, value, graph.field_language, strict=False):
                    fallback = (cache_key, data)
                continue
            resolved = resolve_field_value(field, data, applicable)
            if resolved.empty:
                continue
            _fill_resolved(state.result, field, resolved, cache_key)
            break
        if field not in state.result.field_sources and fallback is not None and not interrupted:
            _fill_scalar(state.result, field, fallback[1], fallback[0])


def _actor_keys(name: str, identity: Mapping[str, frozenset[int]]) -> set[str]:
    """一个演员名的比较键集合, 任一键相同即同一人.

    键有两类: 名字写法 (规范名与括号里的别名, 全半角、空格、大小写不计); 演员库里命中的实体 id
    (``identity``: 名字 → 库内实体, 按展示名或别名表查到的; 没有库的场合为空), 不同艺名只要库里登记为同一人就算同一人.
    """
    canonical, aliases = split_actor_aliases(normalize_actor_name(name))
    keys = {key for key in (_gender_key(item) for item in (canonical, *aliases)) if key}
    for piece in (name, canonical, *aliases):
        keys.update(f"#{entity}" for entity in identity.get(piece, ()))
    return keys


def _same_actor_matcher(
    candidate: Sequence[FilmActor], identity: Mapping[str, frozenset[int]]
) -> Callable[[FilmActor], int | None]:
    """返回「在 candidate 里找同一个人」的函数, 找不到返回 None, 找到返回下标."""
    candidate_keys = [_actor_keys(item.name, identity) for item in candidate]

    def find(actor: FilmActor) -> int | None:
        keys = _actor_keys(actor.name, identity)
        return next((i for i, other in enumerate(candidate_keys) if keys & other), None)

    return find


def _superset_extras(
    base: Sequence[FilmActor], candidate: Sequence[FilmActor], identity: Mapping[str, frozenset[int]]
) -> list[FilmActor] | None:
    """``candidate`` 是 ``base`` 的严格超集时返回多出的演员 (候选里的顺序); 否则 ``None``.

    超集: ``base`` 里每个人都能在 ``candidate`` 里找到同一人, 且 ``candidate`` 还有 ``base`` 没有的非男优.
    多出来的人里已知是男优的不算: javdb 等站把男优也列进演员栏, 只因多了男优就换名单会让库里演员表混进男优.
    """
    find = _same_actor_matcher(candidate, identity)
    matched: set[int] = set()
    for item in base:
        hit = find(item)
        if hit is None:
            return None
        matched.add(hit)
    extras = [
        item for i, item in enumerate(candidate) if i not in matched and item.name and item.gender != ActorGender.MALE
    ]
    return extras or None


def _is_capped_javlibrary(key: SourceKey, actors: Sequence[FilmActor]) -> bool:
    return key.split(":", 1)[0] == str(SiteName.JAVLIBRARY) and len(actors) == JAVLIBRARY_ACTOR_DISPLAY_CAP


def _merge_actor_lists(
    sources: Sequence[tuple[SourceKey, Sequence[FilmActor]]], identity: Mapping[str, frozenset[int]]
) -> tuple[SourceKey, list[FilmActor]]:
    """按链序给出的各来源演员名单 (非空) 合成最终名单, 返回 ``(来源, 名单)``. 规则按顺序:

    1. 主选: 链上第一个非空来源. 例外: javlibrary 每部最多只列 10 人, 恰为 10 人时不能单独定名单,
       链上有别的来源给出演员就以别的为准 (只有它时照用, 由 ``actor_completeness_warnings`` 标「可能不全」).
    2. 超集: 链上别的来源把当前名单整个包含且还有更多人 (``_superset_extras``) 时改用它, 取链上优先级最高的,
       换完再看有没有更大的超集, 直到不能再扩; 来源记为最后补人的那个.
    3. 交叉验证: 互不包含的名字里, 不在当前名单的人只要出现在至少两个独立来源 (同一站点的不同语言算一个) 就补进来;
       只在单一来源出现的不直接采用. 子集 / 超集判断之外的别片名单 (合集误配) 因此不会整份混入.
    4. 顺序: 最初主选来源的顺序在前, 补进的人按来源链序接在后面; 男优不因 2、3 补入.

    名字是否同一人按 ``_actor_keys`` 比 (名字写法加演员库别名表).
    """
    if not sources:
        raise ValueError("no actor sources")
    primary = next(
        ((key, actors) for key, actors in sources if not _is_capped_javlibrary(key, actors)),
        sources[0],
    )
    source, current_list = primary[0], [item.model_copy() for item in primary[1]]
    while True:
        for key, actors in sources:
            if key == source:
                continue
            extras = _superset_extras(current_list, actors, identity)
            if extras is not None:
                current_list = [*current_list, *(item.model_copy() for item in extras)]
                source = key
                break
        else:
            break
    # 交叉验证: 统计不在当前名单里的人在多少个独立站点出现.
    find_current = _same_actor_matcher(current_list, identity)
    pending: list[tuple[FilmActor, set[str]]] = []
    for key, actors in sources:
        site = key.split(":", 1)[0]
        for item in actors:
            if not item.name or item.gender == ActorGender.MALE or find_current(item) is not None:
                continue
            item_keys = _actor_keys(item.name, identity)
            for known, sites in pending:
                if item_keys & _actor_keys(known.name, identity):
                    sites.add(site)
                    break
            else:
                pending.append((item, {site}))
    for item, sites in pending:
        if len(sites) >= ACTOR_MIN_INDEPENDENT_SOURCES:
            current_list.append(item.model_copy())
    return source, current_list


ACTOR_MIN_INDEPENDENT_SOURCES = 2


def _resolve_actors(graph: FetchGraph, state: ExecutionState) -> None:
    """演员名单已定后 (第一段或第二段): 按 ``_merge_actor_lists`` 用链上已取到的来源重新合成. 幂等, 可重复调用."""
    field = MetadataField.ACTORS
    chain = graph.field_chains[field]
    if state.result.field_sources.get(field) not in {node.cache_key for node in chain}:
        return
    sources = [
        (node.cache_key, data.actors)
        for node in chain
        if (data := state.fetched.get(node.cache_key)) is not None and data.actors
    ]
    if not sources:
        return
    source, actors = _merge_actor_lists(sources, state.actor_identity)
    if [item.name for item in actors] != [item.name for item in state.result.actors] or (
        source != state.result.field_sources[field]
    ):
        current().debug("actors merged across sources", source=source, count=len(actors))
    state.result.actors = actors
    state.result.field_sources[field] = source


def _acceptable_text(
    field: MetadataField, value: object, field_language: Mapping[MetadataField, Language], *, strict: bool
) -> bool:
    """标题 / 简介候选能否被采用: 含解码替换字符的永不采用; 标题目标语言是日文时, 只可能是中文的写法不当作日文原名.

    ``strict`` 为 False 只拦乱码: 整条链上都没有合格候选时用它兜底, 不让标题为空.
    """
    if field not in (MetadataField.TITLE, MetadataField.PLOT) or not isinstance(value, str):
        return True
    if is_garbled(value):
        return False
    if strict and field == MetadataField.TITLE and field_language.get(field) == Language.JP:
        return not looks_chinese_not_japanese(value)
    return True


def _resolve_lang(
    site: str,
    field: MetadataField,
    field_language: FieldLanguage,
    multi_lang_fields: frozenset[MetadataField] = LANG_METADATA_FIELD_SET,
    multi_lang_sites: frozenset[SourceName] = MULTI_LANGUAGE_SOURCE_IDS,
) -> Language | None:
    lang = field_language.get(field)
    return lang if field in multi_lang_fields and site in multi_lang_sites else None


def _cache_key(site: str, lang: Language | None) -> SourceKey:
    return f"{site}:{lang}" if lang else site


@dataclass
class FetchNode:
    """site + lang 唯一确定一次获取."""

    site: str
    lang: Language | None

    @property
    def cache_key(self) -> SourceKey:
        return _cache_key(self.site, self.lang)


@dataclass
class FetchGraph:
    nodes: list[FetchNode]
    field_chains: dict[MetadataField, list[FetchNode]]
    field_language: dict[MetadataField, Language] = _f(default_factory=dict)
    """字段目标语言; 取值期用它拒绝与目标语言不符的标题候选."""

    def __str__(self) -> str:
        return "\n".join(
            f"{field}: {' -> '.join(node.cache_key for node in chain)}" for field, chain in self.field_chains.items()
        )


def build_graph(
    field_priority: FieldPriority,
    field_language: FieldLanguage,
    multi_lang_fields: frozenset[MetadataField] = LANG_METADATA_FIELD_SET,
    multi_lang_sites: frozenset[SourceName] = MULTI_LANGUAGE_SOURCE_IDS,
) -> FetchGraph:
    # 节点集合由字段链的并集推导: 被全部字段排除的站点不产生节点.
    # 登记顺序 = 字段与优先级链上的首次出现顺序, 该顺序决定 sites_queried / failed 的写入顺序.
    # 站点只要在任一字段上需要语言, 该站统一用带语言节点 (一次请求同时满足两类字段).
    site_langs: dict[str, set[Language]] = defaultdict(set)
    for field in ALL_FIELDS:
        for site in field_priority[field]:
            lang = _resolve_lang(str(site), field, field_language, multi_lang_fields, multi_lang_sites)
            if lang is not None:
                site_langs[str(site)].add(lang)

    registry: dict[SourceKey, FetchNode] = {}
    for field in ALL_FIELDS:
        for site in field_priority[field]:
            name = str(site)
            langs: list[Language | None] = [lang for lang in Language if lang in site_langs[name]] or [None]
            for lang in langs:
                cache_key = _cache_key(name, lang)
                if cache_key not in registry:
                    registry[cache_key] = FetchNode(site=name, lang=lang)

    # 按字段沿优先级链匹配节点.
    field_chains: dict[MetadataField, list[FetchNode]] = {}
    for field in ALL_FIELDS:
        chain: list[FetchNode] = []
        seen: set[SourceKey] = set()
        for site in field_priority[field]:
            field_lang = _resolve_lang(str(site), field, field_language, multi_lang_fields, multi_lang_sites)
            node = _find_best_node(str(site), field_lang, registry)
            if node and node.cache_key not in seen:
                chain.append(node)
                seen.add(node.cache_key)
        field_chains[field] = chain

    return FetchGraph(nodes=list(registry.values()), field_chains=field_chains, field_language=dict(field_language))


def _find_best_node(site: str, field_lang: Language | None, registry: dict[SourceKey, FetchNode]) -> FetchNode | None:
    # field_lang 为 None 时优先无语言节点, 再回退到任意语言节点.
    if field_lang:
        return registry.get(_cache_key(site, field_lang))
    if site in registry:
        return registry[site]
    for lang in Language:
        key = _cache_key(site, lang)
        if key in registry:
            return registry[key]
    return None


def _dedupe_names(names: list[str]) -> list[str]:
    seen: set[str] = set()
    out: list[str] = []
    for n in names:
        if not n or n in seen:
            continue
        seen.add(n)
        out.append(n)
    return out


def _dedupe_film_actors(actors: list[FilmActor]) -> list[FilmActor]:
    seen: dict[str, FilmActor] = {}
    order: list[str] = []
    for item in actors:
        if not item.name:
            continue
        existing = seen.get(item.name)
        if existing is None:
            seen[item.name] = item.model_copy()
            order.append(item.name)
        elif existing.gender == ActorGender.UNKNOWN and item.gender != ActorGender.UNKNOWN:
            seen[item.name] = item.model_copy()
    return [seen[name] for name in order]


def _gender_key(name: str) -> str:
    """性别匹配键: 全半角与空格差异 (``成瀬 心美`` / ``成瀬心美``) 不当成两个人."""
    return "".join(unicodedata.normalize("NFKC", name).split()).casefold()


def _fill_actor_genders(result: AggregatedMetadata, fetched: Mapping[SourceKey, MediaMetadata | None]) -> None:
    """名单已锁定后, 按展示名从各源填空性别 (名字比较忽略全半角与空格). 不改名单与顺序.

    DMM TV 一类来源演员全是未知, 靠这里借其它来源的男 / 女确定; 借不到的保持未知.
    """
    by_name = {_gender_key(item.name): item for item in result.actors}
    for data in fetched.values():
        if data is None:
            continue
        for src in data.actors:
            dest = by_name.get(_gender_key(src.name))
            if dest is None:
                continue
            if dest.gender == ActorGender.UNKNOWN and src.gender != ActorGender.UNKNOWN:
                dest.gender = src.gender


def _sanitize_aggregated_lists(meta: AggregatedMetadata) -> None:
    # 同名重复视为噪声 (源站布局镜像 / 爬虫瑕疵), 不入库存.
    meta.actors = _dedupe_film_actors(meta.actors)
    meta.tags = _dedupe_names(meta.tags)
    meta.directors = _dedupe_names(meta.directors)


def _fill_scalar(
    result: AggregatedMetadata,
    field: MetadataField,
    data: MediaMetadata,
    source_key: SourceKey,
) -> None:
    if field == MetadataField.ACTORS:
        result.actors = [item.model_copy() for item in data.actors]
    else:
        setattr(result, field, getattr(data, field))
    result.field_sources[field] = source_key


def _fill_resolved(
    result: AggregatedMetadata,
    field: MetadataField,
    resolved: ResolvedField,
    source_key: SourceKey,
) -> None:
    """写入已按规则收敛的取值."""
    if resolved.names is not None:
        if field == MetadataField.DIRECTORS:
            result.directors = list(resolved.names)
        elif field == MetadataField.TAGS:
            result.tags = list(resolved.names)
        else:
            raise ValueError(f"字段 {field} 不按名单收敛")
    else:
        setattr(result, field, resolved.value)
    result.field_sources[field] = source_key


def _assemble_url_fields(
    graph: FetchGraph,
    fetched: Mapping[SourceKey, MediaMetadata | None],
    result: AggregatedMetadata,
    cache_keys: Collection[SourceKey] | None = None,
) -> None:
    """按各字段站点顺序拼接已抓结果的图片地址, 相同地址只保留首次出现. 空值与未返回的站跳过, 不改变相对顺序.

    ``cache_keys`` 限定参与拼接的节点, 段间注入只取第一段节点; 省略时取全部已抓结果.
    """
    for field, dst in URL_FIELD_MAP.items():
        urls: list[str] = []
        for node in graph.field_chains[field]:
            if cache_keys is not None and node.cache_key not in cache_keys:
                continue
            data = fetched.get(node.cache_key)
            if data is None:
                continue
            value = getattr(data, field, None)
            if not value:
                continue
            items = [value] if isinstance(value, str) else value
            urls.extend(v for v in items if v)
        setattr(result, dst, list(dict.fromkeys(urls)))


def _resolve_release_dates(graph: FetchGraph, state: ExecutionState) -> None:
    """沿 RELEASE 链分别取第一个非空的实体发售日与配信日, ``release`` 实体优先.

    两个日期各自独立取值 (可来自不同站); ``release`` 取 实体日 > 配信日 > 已按链取到的原值,
    ``field_sources["release"]`` 指向实际给出该日期的站. 没有任何站声明日期种类时保持原值与来源.
    """
    physical: tuple[str, SourceKey] | None = None
    digital: tuple[str, SourceKey] | None = None
    for node in graph.field_chains[MetadataField.RELEASE]:
        data = state.fetched.get(node.cache_key)
        if data is None:
            continue
        if physical is None and data.release_physical:
            physical = (data.release_physical, node.cache_key)
        if digital is None and data.release_digital:
            digital = (data.release_digital, node.cache_key)
    result = state.result
    result.release_physical = physical[0] if physical else None
    result.release_digital = digital[0] if digital else None
    chosen = physical or digital
    if chosen is not None:
        result.release = chosen[0]
        result.field_sources[MetadataField.RELEASE] = chosen[1]


def _assemble_aggregate_fields(graph: FetchGraph, state: ExecutionState) -> None:
    """按各字段站点顺序拼接已抓结果. 空值与未返回的站跳过, 不改变相对顺序."""
    _assemble_url_fields(graph, state.fetched, state.result)
    _resolve_release_dates(graph, state)

    extrafanart: dict[str, list[str]] = {}
    for node in graph.field_chains[MetadataField.EXTRAFANART]:
        ck = node.cache_key
        data = state.fetched.get(ck)
        if data is not None and data.extrafanart:
            extrafanart[ck] = data.extrafanart
    state.result.extrafanart_urls = extrafanart

    scores: list[SourcedScore] = []
    for node in graph.field_chains[MetadataField.SCORE]:
        ck = node.cache_key
        data = state.fetched.get(ck)
        if data is not None and data.score is not None:
            scores.append(SourcedScore(site=ck, score=normalize_score(data.score, data.score_max)))
    state.result.scores = scores

    for ck, data in state.fetched.items():
        if data is None:
            continue
        if data.external_id and ck not in state.result.external_ids:
            state.result.external_ids[ck] = data.external_id
        if data.source_url and ck not in state.result.source_urls:
            state.result.source_urls[ck] = data.source_url


def _normalize_source_text(meta: MediaMetadata) -> MediaMetadata:
    """长文本在进入聚合前收成纯文本并去掉宣传套话 (翻译之前).

    归一只有这一处, 因此字段选择、``raw`` 快照与 merge 拿到的都是同一份规范值;
    函数幂等, 与落库钩子重复调用安全.
    """
    meta.plot = strip_promo_boilerplate(normalize_long_text(meta.plot))
    return meta


async def _fetch_one(
    node: FetchNode,
    query: SearchQuery,
    crawlers: Mapping[str, CrawlerLike],
    db_cache: Mapping[SourceKey, dict],
    partial_result: AggregatedMetadata | None,
) -> tuple[FetchNode, MediaMetadata | None]:
    site, lang = node.site, node.lang
    bind_contextvars(site=site, lang=lang, number=query.number)

    q = copy.copy(query)
    q.partial_result = partial_result
    options = FetchOptions(lang) if lang else None

    # 优先复用 db_cache 快照.
    cached = None
    if lang:
        cached = db_cache.get(_cache_key(site, lang))
    else:
        for key_candidate in (site, *(f"{site}:{lang}" for lang in Language)):
            if key_candidate in db_cache:
                cached = db_cache[key_candidate]
                break

    if cached:
        try:
            meta = MediaMetadata(**cached)
            current().note_cache_hit(node.cache_key)
            return node, _normalize_source_text(meta)
        except TypeError:
            current().warning("reuse snapshot failed, refetch", site=site, lang=lang)

    crawler = crawlers.get(site)
    if crawler is None:
        return node, None

    async def _fetch() -> MediaMetadata | None:
        return await crawler.fetch(q, options)

    fetched = await invoke_source(node.cache_key, _fetch)
    if fetched is None:
        return node, None
    return node, _normalize_source_text(fetched)
