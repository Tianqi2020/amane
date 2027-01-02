"""字段级多源聚合.

建图: ``compile_priority`` 给出各字段的站点顺序, ``site + lang`` 唯一确定一次获取的节点;
字段链是聚合真值, 单源字段取值顺序与多源字段拼接顺序都由它决定.
执行: 未声明依赖的节点并发请求, 声明 ``SourceTrait.NEEDS_PARTIAL`` 的来源在第二段并发请求;
段间把已定值的单源字段与第一段已抓到的图片地址交给第二段 (只读). 单源字段沿链取第一个非空值, 链上存在未处理节点时中断该字段.
声明 ``SourceTrait.RESCUE`` 的兜底来源不进字段链: 前两段与字段装配结束后按需作为第三段请求, 见 ``rescue``.
不在 crawlers 映射中的站点标成已处理空结果, 不写入 failed / sites_queried, 也不调用 invoke_source.
"""

import asyncio
import copy
import dataclasses
import hashlib
import re
import time
from collections import defaultdict
from collections.abc import Awaitable, Callable, Collection, Coroutine, Generator, Iterable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from dataclasses import field as _f
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Any, Protocol, runtime_checkable
from urllib.parse import urlsplit

import structlog
from structlog.contextvars import bind_contextvars

from ..config.manager import DEFAULT_TITLE_NOISE_PATTERNS, LANG_METADATA_FIELD_SET
from ..crawlers import partial as page_gaps
from ..crawlers.cast_names import clean_cast_names  # (fork)
from ..crawlers.editions import (  # (fork)
    FORMAT_KINDS,
    EditionKind,
    ProductKey,
    image_cid,
    is_edition_label_series,
    is_remaster_series,
    marker_kind,
    parse_cid,
    source_edition,
    strip_edition_markers,
    tight_window,
    url_cid,
)
from ..crawlers.hint import hint_conflict, year_conflict_corroborated
from ..crawlers.http import CapturedPage, collect_details
from ..crawlers.minnano_reuse import REUSED_MISS_DETAIL  # (fork)
from ..crawlers.models import CdnProbe, FetchOptions, FilmActor, MediaMetadata, SearchHint, SearchQuery, normalize_score
from ..crawlers.number_routing import number_prefixes
from ..crawlers.parsing import NumberMatch, number_match, prefix_digits
from ..crawlers.preferred_id import preferred_for, same_product
from ..crawlers.queue_clock import (
    QueueClock,
    bind_queue_clock,
    current_queue_clock,  # (fork, Q229)
)
from ..crawlers.same_number import node_undecided_scope
from ..crawlers.series_kinds import LONG_RUNTIME_MINS, mentions_compilation  # (fork)
from ..crawlers.site_roles import (
    MULTI_LANGUAGE_SOURCE_IDS,
    OFFICIAL_ARCHIVE_SITES,
    RESCUE_SOURCE_IDS,
    STUDIO_OFFICIAL_SITES,
)
from ..db.facet_rules import (
    PRIMARY_NAME_SITES,
    ResolvedField,
    RuleEntry,
    RulesByKind,
    drop_foreign_brand_rules,
    r18_ids_from_snapshots,
    resolve_field_value,
)
from ..db.models import (
    RULE_REASON_PREFIX,
    RULE_REVIEW_EDITION,
    RULE_REVIEW_MALE,
    RULE_REVIEW_RELEASE,
    RULE_REVIEW_SERIES_FIRST,
    RULE_REVIEW_SERIES_LETTER,
    FacetKind,
)
from ..enums import ActorGender, Language, MetadataField, SiteName
from ..live_setting import live
from ..media.cover_watermark import clean_first  # (fork)
from ..media.still_choice import OTHER_EDITION_MARK, REDRAWN_EDITION  # (fork)
from ..net.anon_wall import SKIP_DETAILS_ALL as SKIP_DETAILS
from ..net.errors import (
    BROWSER_PAUSED_DETAIL,  # (fork, Q229)
    FailureReason,
    SourceError,
    attempt_marks,
)
from ..net.recording import clear_exit, last_exit  # (fork)
from ..net.urls import normalize_detail_url, redact_stored_url
from ..observability import SiteOutcomeKind, current, get_recorder, invoke_source
from ..parsing.actor_name import normalize_actor_name, split_actor_aliases
from ..parsing.actor_scrub import scrub_actor_name
from ..parsing.duration import MGS_RUNTIME_SITES
from ..parsing.genre_canon import only_attribute_tags  # (fork)
from ..sources.answered import REMEMBERED_MISS, known_misses  # (fork)
from ..utils.language import has_kana, is_garbled, is_romanized, looks_chinese_not_japanese
from ..utils.name_key import is_placeholder_name, match_key, strip_custom_marker  # (fork)
from ..utils.text import (
    decode_entities,
    normalize_long_text,
    strip_number_prefix,
    strip_promo_boilerplate,
    strip_title_noise,
)
from ..utils.trailer_quality import best_first, trailer_quality  # (fork)
from .actor_identity import identity_key  # (fork)
from .actor_merge import (
    ACTOR_MIN_INDEPENDENT_SOURCES,
    CAST_CLEANED_SITES,
    JAVLIBRARY_ACTOR_DISPLAY_CAP,
    NON_INDEPENDENT_SITES,
    OFFICIAL_ACTOR_SITES,
    SHORT_DUPLICATE_WARNING,
    SIMPLIFIED_NAME_WARNING,
    SIMPLIFIED_SINGLE_WARNING,
    TRANS_REVIEW_REASON,
    ActorEntity,
    ActorMerge,
    ExtraCostar,
    MaleDispute,
    MaleScreen,
    ReplacedName,
    UnsettledName,
    _Matcher,
    _nameless_list,
    collapse_short_duplicates,
    corroborate_only,
    costar_is_protected,
    costar_matcher,
    find_extra_costars,
    gender_key,
    has_official_list,
    is_capped_javlibrary,
    is_role_name,
    is_trans_film,
    library_linked,
    lists_overlap,
    merge_actor_lists,
    protected_names_from_marks,
    replace_single_site_in_list,
    screen_male_actors,
    settle_display_names,
    site_group,
)
from .actor_site_ids import credit_parts  # (fork)
from .barred import NOT_CONFLICT  # (fork)
from .cast_count import (  # (fork) 片名人数核对
    Seat,
    SeatKind,
    SeatVerdict,
    count_matches,
    headcount_verdicts,
    official_list_is_complete,
    stated_cast_size,
)
from .cast_evidence import build_cast_evidence  # (fork, Q336)
from .cast_ruling import PagePerson, is_stand_in, rule_cast  # (fork) 出演名单收尾裁定
from .costar_gate import (  # (fork) 共演缺口触发的第三段少走一次
    COMPLETE_CAST_SITES,
    COSTAR_AGREED,
    COSTAR_ASKED_AT_ONCE,
    NOT_FULL_CAST,
    agreeing_lists,
    batches,
    official_cast_settled,
    upgrade_given_cast,
    weakly_supported,
)
from .disagreement import find_field_disagreements
from .edition_decision import (
    DEFAULT_TOLERANCE,
    FILE_CONFLICT_TEXT,
    UNDECIDED_NO_MATCH,
    EditionDecision,
    EditionFacts,
    EditionTolerance,
    conflicting_minutes,
    evidence_snapshots,
    snapshot_kinds,
)
from .edition_decision import decide as decide_edition
from .given_name import is_given_name  # (fork)
from .identity import (
    AUTHORITATIVE_SITES,
    FALLBACK_DIMENSION,
    NO_POSITIVE_CONFLICT_BASIS,  # (fork)
    NO_POSITIVE_DIMENSION,
    OVERRIDE_DECISIONS,
    PREFIX_MAKER_BASIS,
    REISSUE_BASIS,
    RESCUE_UNVERIFIED_DIMENSION,
    USER_WITNESS_BASIS,
    WITNESS_BASIS,
    WITNESS_SITE,
    DurationRelation,
    FileWitness,
    Relation,
    SiteExclusion,
    SiteView,
    WitnessDecision,
    WitnessReport,
    WitnessStrength,
    actor_entity_scope,
    build_views,
    compare_views,
    decision_basis,
    dispute_by_witness,
    duration_screen,
    exclude_by_witness,
    exclusions_by_key,
    image_barred_sites,
    is_legacy_mark,
    is_nfo_tainted_mark,
    is_nfo_witness_mark,
    judge_new_sites,
    judge_sites,
    parse_date,
    prefix_maker_scope,
    protected_first_site,
    released_status,
    unverified_authorities,
    witness_excludes_new_sites,
    witness_relation,
)
from .label_guard import LABEL_IS_MAKER_NOTE, label_copies_maker  # (fork)
from .maker_composite import MakerLexicon, normalize_makers, part_names, split_resolved_maker
from .media_urls import drop_unusable_media  # (fork)
from .models import NON_HTTP_SITES, AggregatedMetadata, AggregateResult, FetchAttempt, SiteObservation, SourcedScore
from .official_cast import SHORT_NAME_HELD_WARNING, HeldName, hold_single_site_short_names, reconcile_official_cast
from .on_demand_gate import (  # (fork) 按需站请求闸门
    FILLED_BY_EARLIER,
    TRIGGER_UNFILLABLE,
    fillable_trigger_fields,
    provisional_rescue_fill,
)
from .page_film import PageFilmFacts  # (fork)
from .pinned import fetch_pinned, pinned_cache_plan, pinned_url, protect_pinned  # (fork)
from .reconcile import NFO_NEVER_FIELDS, NFO_ONLINE_EMPTY_FIELDS, base_site
from .reference_cast import unbacked_reference_names  # (fork)
from .reference_works import ReferenceWorksLookup
from .release_dates import DateSource, ReleaseReview, disagrees, pick_dates
from .release_dates import source_of as date_source_of
from .rescue import (
    EMPTY_CAST_ONLY_SITES,
    INDEPENDENT_WORKS,
    MIN_COSTAR_GROUPS,
    RESCUE_MARK,
    SINGLE_SOURCE_ADOPTIONS,
    CostarIdentity,
    CostarReason,
    CostarStatus,
    RescueNoteKind,
    RescueReason,
    RescueSiteReport,
    RescueStatus,
    RescueTrigger,
    ScalarStatus,
    candidate_value,
    choose_scalar,
    consensus_actors,
    costar_entry,
    empty_fields,
    has_non_male_actor,
    is_image_field,
    judge_costar,
    judge_rescue,
    judge_without_reference,
    known_male_keys,
    non_male_actors,
    rescue_note,
    resolved_view,
    runtime_unmatched,
    triggers,
)
from .same_number_cache import check_note as same_number_check_note
from .same_number_cache import needs_recheck as needs_same_number_recheck
from .same_number_consensus import (
    consensus_hint,
    judge_consensus,
    refetch_sites,
    report_refetch_deferred,
    unproven_missing_sites,
)
from .series_gate import (
    FilmFacts,
    PendingSeries,
    SeriesCensus,
    SeriesGate,
    build_series_gate,
    name_keys,
    number_prefix,
    parse_day,
    series_candidates,
)
from .single_source import (  # (fork) 单一来源的人怎么判
    contested_seats,
    off_era,
    official_names_by_source,
    other_evidence,
    single_source_doubt,
)
from .special_edition import apply_special_edition_tag
from .stale import (
    CONSENSUS_MARK,
    IDENTITY_DEMOTED,
    IDENTITY_DISPUTED,
    IDENTITY_MARK,
    identity_mark,
    is_identity_marked,
    is_identity_released,
    is_rescue_rejudgeable,
    is_stale,
    needs_refetch_mark,
    retry_decision,
)
from .stills_order import order_stills  # (fork)
from .title_completion import complete_title, is_truncated  # (fork)

if TYPE_CHECKING:
    from ..db.repos.costars import FilmPageRow  # (fork)

type ProgressCallback = Callable[[int, int, str], Coroutine[Any, Any, None]]
# 按候选名取治理规则; 返回 None 表示没有可用的规则来源, 此时分类字段不折叠.
type RuleQuery = Mapping[FacetKind, Sequence[str]]
type LoadRules = Callable[[RuleQuery], Coroutine[Any, Any, RulesByKind | None]]
# 按名字查演员库里的实体 id (展示名或别名命中); 用来判断不同艺名是否同一人. 查不到的名字可以不出现在结果里.
# 候选共演 (名字 -> 演员库实体 id) -> (身份核对结果 ``rescue.CostarIdentity`` 的取值, accepted 且演员页作品列表里有本片的站); 没结果的名字可以不出现.
type CheckCostarIdentity = Callable[
    [Mapping[str, Collection[int]]], Coroutine[Any, Any, Mapping[str, tuple[str, frozenset[str]]]]
]
type LoadActorIdentity = Callable[[Collection[str]], Coroutine[Any, Any, Mapping[str, ActorEntity]]]
type LoadCastPages = Callable[[], Coroutine[Any, Any, Sequence[FilmPageRow]]]  # (fork)
type LoadSourceCast = Callable[[], Coroutine[Any, Any, Sequence[tuple[str, Sequence[str]]]]]
"""(fork, Q340) 本片 (总集编) 收录的原片番号与它们的出演者."""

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

logger = structlog.get_logger()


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

ARCHIVE_RESCUE_SITES = frozenset({"wayback_dmm", "wayback_official", "wayback_mgstage"})
"""网页存档里的兜底站: 只因共演缺口触发时不请求."""

RESCUE_TIMEOUT = 180.0
"""第三段 (兜底来源) 每个站取回的时限 (秒), 从请求发起算起、**扣除在共享主机门 (存档门等) 前排队的时间**; 到时记警告, 已补的保留.
排队本身另有上限 (``crawlers.archive.GATE_QUEUE_LIMIT``), 超了记 ``timeout`` / ``queue_timeout``."""
RESCUE_QUEUE_MAX = 1200.0
"""(fork) 取回截止时刻因门前 / solver 前排队最多延长这么多秒 (20 分钟); 超出按 ``queue_timeout`` 记报告. 排队时间不计入取回时限, 但不能无限顺延."""

type SourceName = str | SiteName
type FieldPriority = Mapping[MetadataField, Sequence[SourceName]]
type FieldLanguage = Mapping[MetadataField, Language]
type SourceKey = str


class CompiledPriority(defaultdict[MetadataField, list[str]]):
    """(fork) 编译好的字段链; 另记用户在各字段明确剔除的站 (链上没有某个站不等于用户剔除了它, 比如兜底来源)."""

    excluded: Mapping[MetadataField, frozenset[str]]

    def __init__(
        self,
        default: Callable[[], list[str]],
        overrides: Mapping[MetadataField, list[str]],
        excluded: Mapping[MetadataField, frozenset[str]],
    ) -> None:
        super().__init__(default, overrides)
        self.excluded = excluded


def compile_priority(
    route: Sequence[SourceName],
    prefer: Mapping[MetadataField, Sequence[SourceName]],
    exclude: Mapping[MetadataField, Sequence[SourceName]] | None = None,
) -> CompiledPriority:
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
    return CompiledPriority(lambda: list(route_list), overrides, banned)


def anchor_priority(
    prefer: Mapping[MetadataField, Sequence[SourceName]],
    preferred_sites: Sequence[SourceName],
    preferred_fields: Collection[MetadataField],
) -> dict[MetadataField, list[SourceName]]:
    """``prefer`` 的副本, 其中 ``preferred_fields`` 各字段的优先站点前置 ``preferred_sites`` (首选来源排在全局 field_priority 之前).

    结果仍交给 ``compile_priority`` 编译: 与 route 求交、黑名单剔除与去重都在那里完成.
    """
    out = {field: list(sites) for field, sites in prefer.items()}
    if preferred_sites:
        for field in preferred_fields:
            out[field] = [*preferred_sites, *out.get(field, [])]
    return out


@runtime_checkable
class RoutedCrawler(Protocol):
    """按番号路由的来源: ``accepts`` 返回 ``False`` 的番号引擎不请求它 (没有该方法的来源 / 插件一律参与)."""

    def accepts(self, query: SearchQuery) -> bool: ...


@runtime_checkable
class PrefixRoutedCrawler(Protocol):
    """按番号前缀路由的片商专属站: 被前缀跳过且所有其它来源都没有可用结果时, 引擎对它们做一次兜底放行."""

    def routes_by_prefix(self) -> bool: ...


@runtime_checkable
class FallbackCrawler(Protocol):
    """兜底放行时可以按设置关闭的来源 (站点设置 ``fallback_route``)."""

    def fallback_enabled(self) -> bool: ...


class CrawlerLike(Protocol):
    # 可选: 来源提供 ``accepts(query) -> bool`` 时, 引擎对返回 ``False`` 的番号跳过它 (片商专属站按番号前缀路由);
    # 没有该方法的来源 (插件等) 一律参与.
    # 再可选: ``routes_by_prefix() -> bool`` 为真的来源是「按番号前缀路由」的专属站; 被前缀跳过且所有其它来源都没有可用结果时,
    # 引擎对它们做一次兜底放行 (见 ``execute_graph``).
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
    rescue_sites: Collection[SourceName] = (),
    rescue_fields: Mapping[str, Collection[MetadataField]] | None = None,
    load_actor_identity: LoadActorIdentity | None = None,
    costar_supplement: bool = True,
    costar_record: bool = True,
    suppressed_costars: Collection[str] = (),
    official_cast_min_groups: int = 0,
    approved_costars: Collection[str] = (),
    check_costar_identity: CheckCostarIdentity | None = None,
    witness: FileWitness | None = None,
    on_demand_sites: Collection[SourceName] = (),
    on_demand_late_sites: Collection[SourceName] = (),  # (fork) 第三段第二轮的按需站
    costar_narrow: bool = True,  # (fork) 共演缺口触发的第三段少走一次 (``costar_gate``)
    maker_lexicon: MakerLexicon | None = None,  # (fork) 片商 / 发行商复合写法拆分的库内佐证 (``maker_composite``)
    series_census: SeriesCensus | None = None,  # (fork) 系列闸的库内佐证 (``series_gate``)
    load_cast_pages: LoadCastPages | None = None,  # (fork) 资料页列了本片的演员 (``cast_ruling``)
    load_source_cast: LoadSourceCast | None = None,  # (fork, Q340)
    mixed_credits: Mapping[str, frozenset[str]] | None = None,  # (fork) ``_without_mixed_credits``
    split_pairs: Sequence[SplitPair] = (),  # (fork) ``_holds_split_seat`` / ``_restore_split_seats``
    edition_tolerance: EditionTolerance = DEFAULT_TOLERANCE,  # (fork) 设置 ``video_info.edition_tolerance_*``
) -> AggregateResult:
    fl = field_language or {}
    snapshots = cache or {}

    # 兜底来源不进字段链, 否则它们在链上的未处理节点会中断字段取值; field_priority 里写了它们的也忽略.
    # 它能补哪些字段由调用方按来源声明、字段黑名单与锁定字段算好后经 ``rescue_fields`` 给出.
    # 按需站 (``on_demand_sites``) 例外: 它留在字段链上, 库里有旧快照时照常参与聚合 (前两段不为它发请求), 第三段才按触发条件请求新数据.
    graph = build_graph(
        _without_sites(field_priority, set(rescue_sites) - {str(site) for site in on_demand_sites}),
        fl,
        multi_lang_sites=multi_lang_sites,
    )
    state = await execute_graph(
        graph,
        crawlers,
        query,
        snapshots,
        on_progress=on_progress,
        deferred_sites=deferred_sites,
        load_rules=load_rules,
        rescue_sites=rescue_sites,
        rescue_fields=rescue_fields,
        load_actor_identity=load_actor_identity,
        costar_supplement=costar_supplement,
        costar_record=costar_record,
        suppressed_costars=suppressed_costars,
        official_cast_min_groups=official_cast_min_groups,
        approved_costars=approved_costars,
        check_costar_identity=check_costar_identity,
        witness=witness,
        on_demand_sites=on_demand_sites,
        on_demand_late_sites=on_demand_late_sites,
        costar_narrow=costar_narrow,  # (fork)
        maker_lexicon=maker_lexicon,
        series_census=series_census,
        mixed_credits=mixed_credits,
        split_pairs=split_pairs,  # (fork)
        edition_tolerance=edition_tolerance,  # (fork)
        load_cast_pages=load_cast_pages,  # (fork)
        load_source_cast=load_source_cast,  # (fork, Q340)
    )

    if not state.fetched:
        current().warning("no data fetched from any source")
        return AggregateResult(
            metadata=AggregatedMetadata(number=query.number),
            field_sources={},
            failed_sites=list(state.failed),
            sites_queried=state.sites_queried,
            observations=list(state.observations),
            attempts=list(state.attempts),
            raw={},
            log="",
            skipped_by_prefix=_site_names(state.skipped_by_prefix),
            clue_mismatch_sites=_site_names_of_keys(state, sorted(state.clue_mismatch)),
            undecided_sites=_site_names_of_keys(state, sorted(state.undecided)),
            stale_fallback_sites=_site_names_of_keys(state, sorted(state.stale_fallback)),
            stale_fallback_keys=sorted(state.stale_fallback),
            frozen_sites=sorted(state.frozen_sites),
            rejudged_keys=sorted(state.rejudged_keys),  # (fork)
            circuit_skipped_sites=sorted({key.split(":", 1)[0] for key in state.circuit_skipped}),
            skip_reasons=dict(state.skip_reasons),
            fallback_sites=_site_names_of_keys(state, state.fallback_sites),
            fallback_hits=_site_names_of_keys(state, state.fallback_hits),
            rescue_sources=list(state.rescue_requested),
            rescue_accepted=list(state.rescue_accepted),
            rescue_report=[r.to_dict() for r in state.rescue_reports.values()],
            rescue_notes=list(state.rescue_notes),
            rescue_fields={k: list(v) for k, v in state.rescue_field_sources.items()},
        )

    # 被排除站的快照不进 raw: 下游按 raw 现算的路径 (旧 NFO 比对证据、审核页各来源值、手动选来源、标签译名)
    # 会把认错的片带回来; 它们的比对值已在 excluded_sources 里. 快照本身不再丢掉: 打 ``_identity`` 标记放进 identity_raw,
    # 由调用方随 raw 一起落库保留 (``current_sources`` 跳过它, 见 aggregate/stale.py).
    raw: dict[str, dict] = {
        k: v.source_dump() for k, v in state.fetched.items() if v is not None and k not in state.excluded
    }
    # (fork) 演员名清洗只作用在聚合用的那份 (``_clean_cast_actors``), 第一层 raw 保留来源原样; 清洗了什么记第二层: field_notes['actors']
    for key, data in state.fetched.items():
        if data is not None and key not in state.excluded and data.cast_cleaned:
            notes = state.field_notes.setdefault("actors", [])
            if f"cast_cleaned:{key}" not in notes:
                notes.append(f"cast_cleaned:{key}")
    stamp = datetime.now(UTC).isoformat()
    # held 的站快照留在 raw 里 (它是否同片还没定, 旧 NFO 比对要看到它), 但打 ``_identity`` 标记: 落库后不当证据、缓存模式重新请求.
    for key, exclusion in state.held.items():
        if key in raw:
            raw[key][IDENTITY_MARK] = identity_mark("held", stamp, _mark_details(exclusion))
    # 降级 (同作品、不同商品) 与存疑的站: 数据照常当证据, 但缓存模式不复用它们 (复用缓存修不好错商品), 所以也打标记.
    if state.edition is not None:
        # (fork) 引擎按标题 / 日期 / 片长推断出的版次不写回第一层 raw (那是来源自己的事实), 只记进 field_notes (第二层).
        notes = state.field_notes.setdefault("edition_inferred", [])
        for key, kind in state.edition.kinds.items():
            snapshot = state.fetched.get(key)
            if (
                key in raw
                and kind is not EditionKind.STANDARD
                and snapshot is not None
                and source_edition(snapshot.edition) is None
            ):
                note = f"{key}={kind.value}"
                if note not in notes:
                    notes.append(note)
        if not notes:
            state.field_notes.pop("edition_inferred", None)
    for key, exclusion in state.demoted.items():
        if key in raw and IDENTITY_MARK not in raw[key]:
            raw[key][IDENTITY_MARK] = identity_mark(IDENTITY_DEMOTED, stamp, _mark_details(exclusion))
    for exclusion in state.disputed.values():
        for key in raw:
            if key.split(":", 1)[0] == exclusion.site and IDENTITY_MARK not in raw[key]:
                raw[key][IDENTITY_MARK] = identity_mark(IDENTITY_DISPUTED, stamp, _mark_details(exclusion))
    identity_raw: dict[str, dict] = {
        k: {
            **v.source_dump(),
            IDENTITY_MARK: identity_mark("excluded", stamp, _mark_details(state.excluded[k])),
        }
        for k, v in state.fetched.items()
        if v is not None and k in state.excluded
    }
    stale_excluded = _judge_unfetched_stale(graph, state, {**snapshots, **state.legacy_rejudged}, stamp)  # (fork)
    identity_raw.update(state.legacy_rejudged)  # (fork) 放行的不带标记, 随 ``rejudged_keys`` 去掉库里的旧标记
    identity_raw.update(stale_excluded)
    # (fork) 这些快照的链接与编号在判定之前已照记 (``_keep_stored_refs``), 判成另一部片后撤掉.
    for key in stale_excluded:
        state.result.source_urls.pop(key, None)
        state.result.external_ids.pop(key, None)
    for key, note in state.consensus_notes.items():
        if key in raw:
            raw[key][CONSENSUS_MARK] = dict(note)
        elif key in identity_raw:
            identity_raw[key][CONSENSUS_MARK] = dict(note)
    # 本次实际请求过的兜底来源: 快照打标记, 下游 (证据过滤 / 旧 NFO 比对 / 审核重试) 据此判断, 不靠静态站名清单.
    # 按需站是主来源 (它的快照照常当证据用: 还原和谐字词、标签证据、和旧 NFO 比对), 不打兜底标记.
    for key in _rescue_keys(state):
        if key in raw:
            raw[key][RESCUE_MARK] = True
    # (fork) 版次与文件不同的剧照组打标记: 挑整套剧照 (``still_choice``) 时画面不同的排到最后
    if state.edition is not None:
        redrawn = _redrawn_keys(state.edition)
        for key in state.edition.demoted:
            if key in raw and raw[key].get("extrafanart"):
                raw[key][OTHER_EDITION_MARK] = REDRAWN_EDITION if key in redrawn else True

    apply_special_edition_tag(
        state.result,
        state.usable,
        allowed_sites=field_priority.get(MetadataField.TAGS),
        excluded_sites=getattr(field_priority, "excluded", {}).get(MetadataField.TAGS, ()),
        kinds=state.edition.kinds if state.edition is not None else None,
        demoted=state.demoted_keys,
    )
    _sanitize_aggregated_lists(state.result, _corroborated_directors(state.usable))
    _restore_ambiguous_year_names(state)
    warnings = actor_completeness_warnings(
        raw, state.result.field_sources.get(MetadataField.ACTORS), len(state.result.actors), state.primary_actors
    )
    warnings.extend(state.actor_merge_warnings)
    for text in warnings:
        current().warning("actors may be incomplete", number=query.number, detail=text)
    from .stills_rescue import capture_stills_context  # (fork) 下架片剧照兜底 (引擎在它之前加载, 不能放模块顶部)

    drop_unusable_media(state.result, state.usable, query.number)  # (fork) 空地址图片与挂错的预告片
    _drop_remaster_refs(state)  # (fork, Q325)

    return AggregateResult(
        stills_context=capture_stills_context(graph, state),  # (fork) 下架片剧照兜底
        metadata=state.result,
        field_sources=state.result.field_sources,
        failed_sites=list(state.failed),
        sites_queried=state.sites_queried,
        observations=list(state.observations),
        attempts=list(state.attempts),
        raw=raw,
        identity_raw=identity_raw,
        log="\n".join(warnings),
        warnings=warnings,
        primary_actors=state.primary_actors,
        actor_sources=state.actor_sources,
        excluded_sources=[exclusion.to_dict() for exclusion in _unique_exclusions(state.excluded)],
        held_sources=[exclusion.to_dict() for exclusion in _unique_exclusions(state.held)],
        witness=(
            state.witness_report.to_dict()
            if state.witness_report is not None and state.witness_report.decision is not WitnessDecision.NONE
            else None
        ),
        field_disagreements=state.disagreements,
        evidence_fill_sites=_evidence_fill_sites(graph, state),
        rule_reviews=_rule_reviews(state),
        identity_disputes=[exclusion.to_dict() for exclusion in state.disputed.values()],
        unverified_keys=sorted(state.unverified),  # (fork, Q579)
        demoted_sources=[exclusion.to_dict() for exclusion in _unique_exclusions(state.demoted)],
        duration_relations={site: str(rel) for site, rel in state.duration.items()},
        released_invalid=dict(state.released_invalid),
        main_sites=list(state.main_sites),
        field_notes={k: list(v) for k, v in _with_placeholder_notes(state).items()},
        skipped_by_prefix=_site_names(state.skipped_by_prefix),
        clue_mismatch_sites=_site_names_of_keys(state, sorted(state.clue_mismatch)),
        undecided_sites=_site_names_of_keys(state, sorted(state.undecided)),
        stale_fallback_sites=_site_names_of_keys(state, sorted(state.stale_fallback)),
        stale_fallback_keys=sorted(state.stale_fallback),
        frozen_sites=sorted(state.frozen_sites),
        rejudged_keys=sorted(state.rejudged_keys),  # (fork)
        circuit_skipped_sites=sorted({key.split(":", 1)[0] for key in state.circuit_skipped}),
        skip_reasons=dict(state.skip_reasons),
        fallback_sites=_site_names_of_keys(state, state.fallback_sites),
        fallback_hits=_site_names_of_keys(state, state.fallback_hits),
        rescue_sources=list(state.rescue_requested),
        rescue_accepted=list(state.rescue_accepted),
        rescue_report=[r.to_dict() for r in state.rescue_reports.values()],
        rescue_notes=list(state.rescue_notes),
        rescue_fields={k: list(v) for k, v in state.rescue_field_sources.items()},
        costars=_all_costars(state),
        cast_evidence=build_cast_evidence(state),  # (fork, Q336)
        agreed_cast=[list(names) for names in state.agreed_cast],  # (fork)
        remaster_dropped=sorted(_foreign_remaster_keys(state) | state.remaster_unlisted),  # (fork, Q559)
    )


def _held_costar_entry(held: HeldName) -> dict[str, Any]:
    """被拿掉的单站短名的待审行 (来源站与原写法在 ``sources`` / ``written``)."""
    extra = ExtraCostar(actor=FilmActor(name=held.name), written=dict(held.written), groups=held.groups)
    reason = CostarReason.IDENTITY_AMBIGUOUS if held.ambiguous else CostarReason.SHORT_NAME
    return costar_entry(extra, CostarStatus.PENDING, reason)


def _replaced_costar_entry(replaced: ReplacedName) -> dict[str, Any]:
    """主合并里被演员库已知实体换掉的单站写法的待审行: 名字没有悄悄消失, 采纳 = 她另是一人, 撤回 = 确是被换上的那一位."""
    extra = ExtraCostar(actor=FilmActor(name=replaced.name), written=dict(replaced.written), groups=replaced.groups)
    return costar_entry(extra, CostarStatus.PENDING, CostarReason.SINGLE_SOURCE)


def _excluded_cast(
    state: ExecutionState, snapshots: Mapping[SourceKey, dict], other_film: Collection[str]
) -> list[tuple[list[str], str]]:
    """(fork) 同番号另一部片的来源 (``_other_film_sites``) 写的非男演员, 一个来源一项 ``(名单, 哪里写的)``.
    不是因冲突丢掉的 (``NOT_CONFLICT``: 兜底没核实等, 多半就是本片) 不算."""
    out: list[tuple[list[str], str]] = []
    for key in dict.fromkeys([*state.fetched, *snapshots]):
        site = key.split(":", 1)[0]
        if site not in other_film:
            continue
        if (exclusion := state.excluded.get(key)) is not None:
            reason = getattr(exclusion, "reason", None) or exclusion.basis
        else:
            mark = (snapshots.get(key) or {}).get(IDENTITY_MARK)
            reason = mark.get("reason") if isinstance(mark, Mapping) else None
        if str(reason or "") in NOT_CONFLICT:
            continue
        data = state.fetched.get(key)
        source = data.source_dump() if data is not None else snapshots.get(key) or {}
        names = [
            str(a["name"])
            for a in source.get("actors") or []
            if isinstance(a, Mapping) and a.get("name") and a.get("gender") != str(ActorGender.MALE)
        ]
        if names:
            out.append((names, f"{site} 那一份 (身份判定为另一部片)"))
    return out


def _other_film_sites(graph: FetchGraph, state: ExecutionState, snapshots: Mapping[SourceKey, dict]) -> set[str]:
    """(fork) 同番号、被身份判定排除的来源站: 这次排除的、只在库里的旧快照里判出或早先标过的 (旧 NFO 不算)."""
    keys: set[str] = set(state.excluded) | set(_judge_unfetched_stale(graph, state, snapshots, "", quiet=True))
    keys |= {
        key
        for key, snap in snapshots.items()
        if state.fetched.get(key) is None
        and isinstance(mark := snap.get(IDENTITY_MARK), Mapping)
        and mark.get("state") == "excluded"
    }
    return {key.split(":", 1)[0] for key in keys} - {str(SiteName.LOCAL_NFO)}


async def _rule_cast(
    state: ExecutionState,
    load_actor_identity: LoadActorIdentity | None,
    load_cast_pages: LoadCastPages | None,
    other_film: Collection[str] = (),
    excluded_cast: Sequence[tuple[Sequence[str], str]] = (),
) -> None:
    """(fork) 主合并与共演补充之后, 拿全部网上来源裁定一次名单与共演记录 (``aggregate/cast_ruling.py``)."""
    if not state.costar_record or not state.result.actors or MetadataField.ACTORS not in state.result.field_sources:
        return
    snapshots: dict[str, MediaMetadata] = {
        key: data
        for key, data in state.usable.items()
        if data is not None and key.split(":", 1)[0] != str(SiteName.LOCAL_NFO)
    }
    for cand in state.rescue_candidates:
        if MetadataField.ACTORS in cand.wanted:
            snapshots.setdefault(cand.key, cand.data)
    sources = [
        (key, [a for a in data.actors if a.gender is not ActorGender.MALE])
        for key, data in snapshots.items()
        if data.actors
    ]
    raw_names: dict[str, list[str]] = {}
    for key, data in snapshots.items():
        original = state.fetched.get(key) or data
        raw_names[key] = [str(a["name"]) for a in original.source_dump()["actors"]]
    pages: list[PagePerson] = []
    if load_cast_pages is not None:
        try:
            pages = [PagePerson(*row) for row in await load_cast_pages()]
        except Exception as error:
            current().warning("cast pages unavailable", error=str(error))
    elsewhere = [(n, p.elsewhere) for p in pages if p.elsewhere for n in (p.name, *p.names)]
    pages = [p for p in pages if not p.elsewhere]
    state.cast_pages = pages  # (fork, Q336) 演员表改动的依据记录用
    males = [a for a in state.result.actors if a.gender is ActorGender.MALE]
    listed = [a for a in state.result.actors if a.gender is not ActorGender.MALE]
    await _load_names_identity(
        load_actor_identity,
        state,
        [
            listed,
            *(actors for _, actors in sources),
            [FilmActor(name=p.name) for p in pages],
            [FilmActor(name=n) for p in pages for n in p.costars],  # (fork, Q324) 条目里的别名、旧名认成名单上那位
            [FilmActor(name=n) for n, _ in elsewhere],
            [FilmActor(name=n) for names, _ in excluded_cast for n in names],
        ],
    )
    ruling = rule_cast(
        listed,
        _all_costars(state),
        sources,
        raw_names,
        state.actor_identity,
        stated=_stated_headcount(state),
        compilation=any(
            (data.title and mentions_compilation(data.title)) or any("総集" in t or "总集" in t for t in data.tags)
            for data in snapshots.values()
        ),
        approved=state.approved_costars,
        suppressed=state.suppressed_costars,
        pages=pages,
        other_film=other_film,
        elsewhere=elsewhere,
        excluded_lists=excluded_cast,
        protected=lambda name: _costar_protected(state, ExtraCostar(FilmActor(name=name), {}, ()), film=False),
        facts=_page_film_facts(state, snapshots),
    )
    state.ruled_costars = ruling.entries
    if ruling.removed:
        _drop_listed(state, set(ruling.removed))
    for item, keys in ruling.added:
        state.result.actors = [*state.result.actors, item]
        state.actor_sources[item.name] = list(keys)
        if keys:
            state.result.item_sources.setdefault("actors", {})[item.name] = keys[0]
    if ruling.removed or ruling.added:
        current().info(
            "cast ruled",
            number=state.number,
            removed=ruling.removed,
            added=[item.name for item, _ in ruling.added],
            males=len(males),
        )


async def _borrow_cast(graph: FetchGraph, state: ExecutionState, load_source_cast: LoadSourceCast | None) -> None:
    """(fork, Q338 / Q340) 本体各站 (旧 NFO 不算) 都没有女演员时, 借同一作品别的版次的 (``MediaMetadata.edition_cast``),
    没有再借总集编收录原片的. 出处写进字段来源与逐人来源. 只写名 / 角色名 / 占位的不借, 超过片名写明人数时分不出谁是, 一位都不借;
    撤回过的不借回来. 借不到就空着. 每次聚合重新算, 本体来源给了名单后借来的自然退出."""
    if MetadataField.ACTORS not in graph.field_chains:
        return
    web = {k: d for k, d in state.usable.items() if d is not None and k.split(":", 1)[0] not in NON_INDEPENDENT_SITES}
    if any(a.gender is not ActorGender.MALE for data in web.values() for a in data.actors):
        return
    lists: list[tuple[str, list[FilmActor]]] = [
        (f"{key.split(':', 1)[0]}:edition={data.edition_cast_from}", list(data.edition_cast))
        for key, data in web.items()
        if data.edition_cast
    ]
    if not lists and load_source_cast is not None:
        try:
            lists = [
                (f"compilation:{number}", [FilmActor(name=n, gender=ActorGender.FEMALE) for n in names])
                for number, names in await load_source_cast()
            ]
        except Exception as error:
            current().warning("compilation source cast unavailable", error=str(error))
            return
    matcher = _Matcher(state.actor_identity)
    borrowed: list[tuple[str, list[FilmActor]]] = []
    people: list[tuple[FilmActor, str]] = []
    several: list[tuple[str, FilmActor]] = []  # (fork, Q340) 多人原片的: 只记待审, 用户采纳过的才补
    for origin, actors in lists:
        taken = [
            a
            for a in actors
            if a.gender is not ActorGender.MALE
            and not is_given_name(a.name)
            and not is_stand_in(a.name)
            and not is_role_name(a.name)
            and not any(matcher.same(a.name, gone) for gone in state.suppressed_costars)
        ]
        if origin.startswith("compilation:") and len(actors) > 1:
            several.extend((origin, a) for a in taken)
            taken = [a for a in taken if any(matcher.same(a.name, ok) for ok in state.approved_costars)]
        if not taken:
            continue
        borrowed.append((origin, taken))
        for actor in taken:
            if not any(matcher.same(actor.name, other.name) for other, _ in people):
                people.append((actor, origin))
    _hold_source_cast(state, matcher, several, [actor.name for actor, _ in people])
    stated = _stated_headcount(state)
    if not people or (stated is not None and len(people) > stated):
        if people:
            current().info("borrowed cast exceeds the stated headcount", number=state.number, stated=stated)
        return
    state.borrowed_cast = borrowed
    state.result.actors = [*state.result.actors, *(actor for actor, _ in people)]
    state.result.field_sources[MetadataField.ACTORS] = people[0][1]
    state.result.item_sources.setdefault("actors", {}).update({actor.name: key for actor, key in people})
    state.primary_actors = [actor.name for actor, _ in people]
    state.actor_sources.update({actor.name: [key] for actor, key in people})
    notes = state.field_notes.setdefault(str(MetadataField.ACTORS), [])
    notes.extend(f"borrowed_cast:{key}" for key, _ in borrowed if f"borrowed_cast:{key}" not in notes)
    current().info("cast borrowed", number=state.number, sources=[key for key, _ in borrowed])


def _hold_source_cast(
    state: ExecutionState, matcher: _Matcher, several: Sequence[tuple[str, FilmActor]], taken: Sequence[str]
) -> None:
    """(fork, Q340) 多人原片的女演员记待审 (出处写原片番号), 由用户定是否真参演; 采纳过的记已补入."""
    found: dict[str, dict[str, str]] = {}
    for origin, actor in several:
        name = next((known for known in found if matcher.same(known, actor.name)), actor.name)
        found.setdefault(name, {})[origin] = actor.name
    for name, written in found.items():
        approved = any(matcher.same(name, known) for known in state.approved_costars)
        if not approved and any(matcher.same(name, known) for known in taken):
            continue  # 单人原片已经证明她参演
        extra = ExtraCostar(actor=FilmActor(name=name), written=written, groups=("compilation",))
        state.costars = [e for e in state.costars if not matcher.same(e["name"], name)]
        state.costars.append(
            costar_entry(
                extra,
                CostarStatus.ADOPTED if approved else CostarStatus.PENDING,
                CostarReason.APPROVED if approved else CostarReason.SINGLE_SOURCE,
            )
        )


def _page_film_facts(state: ExecutionState, snapshots: Mapping[str, MediaMetadata]) -> PageFilmFacts:
    """(fork) 资料页条目要对的本片发售日与片商 (``aggregate/page_film.py``); 各来源写的每个日期都算."""
    return PageFilmFacts(
        release=state.result.release or "",
        studio=state.result.studio or "",
        dates=tuple(
            (key, day)
            for key, data in snapshots.items()
            for day in (data.release, data.release_physical, data.release_digital)
            if day
        ),
    )


def _all_costars(state: ExecutionState) -> list[dict[str, Any]]:
    """第二层的共演记录: 补入判定 (``state.costars``) 加上主合并拿掉的单站名字 (``state.held_costars``, 只在记待审开着时, 同名的以补入判定为准)."""
    if state.ruled_costars is not None:  # (fork) 收尾裁定过的
        return list(state.ruled_costars)
    out = list(state.costars)
    if not state.costar_record:
        return out
    matcher = _Matcher(state.actor_identity)
    for entry in [*state.held_costars, *state.replaced_costars]:
        # 同一人已在待审 / 补入记录里、或已在最终名单里 (别的写法列进来了): 不再记, 免得名单里已有的人还多出待审行
        if not any(matcher.same(entry["name"], other["name"]) for other in out) and not any(
            matcher.same(entry["name"], item.name) for item in state.result.actors
        ):
            out.append(entry)
    listed = {item.name for item in state.result.actors}
    for entry in state.unsettled_costars:
        # 指认待审: 人就在名单里, 待审问的是「挂哪个实体」; 名字后来被换掉 (不在名单里了) 的不记
        if entry["name"] in listed and not any(entry["name"] == other["name"] for other in out):
            out.append(entry)
    return out


def _unsettled_costar_entry(item: UnsettledName) -> dict[str, Any]:
    """名单里同名异人、定不出实体的人的指认待审行 (``IDENTITY_AMBIGUOUS``): 名字已在名单里; 采纳 = 认可落库挂到的实体 (展示名就是这个名字的那个),
    撤回 = 不是这个人, 之后不再补他."""
    extra = ExtraCostar(actor=FilmActor(name=item.name), written=dict(item.written), groups=item.groups, ambiguous=True)
    return costar_entry(extra, CostarStatus.PENDING, CostarReason.IDENTITY_AMBIGUOUS)


_EVIDENCE_FILL_FIELDS = (MetadataField.STUDIO, MetadataField.PUBLISHER, MetadataField.SERIES)


def _evidence_fill_sites(graph: FetchGraph, state: ExecutionState) -> dict[str, list[str]]:
    """(fork) 旧 NFO 比对里「聚合结果为空、取证据里某站的值」只能取这里列的站: 字段链上 (已受字段黑名单与来源顺序约束)、没被排除 / held /
    降级 / 身份存疑, 值不是重制版系列名, 厂牌不是抄的片商名 (``label_guard``)."""
    blocked = set(state.excluded) | set(state.held) | state.demoted_keys
    disputed_sites = {exclusion.site for exclusion in state.disputed.values()}
    usable = state.usable
    out: dict[str, list[str]] = {}
    for name in _EVIDENCE_FILL_FIELDS:
        keys: list[str] = []
        for node in graph.field_chains.get(name, []):
            key = node.cache_key
            data = state.fetched.get(key)
            if data is None or key in blocked or node.site in disputed_sites:
                continue
            value = getattr(data, str(name), None)
            if not value:
                continue
            if name is MetadataField.SERIES and (is_remaster_series(value) or is_edition_label_series(value)):
                continue
            if name is MetadataField.PUBLISHER and label_copies_maker(key, data, usable):  # (fork)
                continue
            keys.append(key)
        out[str(name)] = keys
    return out


def _mark_details(exclusion: SiteExclusion) -> dict[str, Any]:
    """``_identity`` 标记里留的摘要: 谁排的、与谁冲突、哪几维 (差异行的原值不重复存, 快照本身就是原值), 以及**为什么**.

    ``reason`` 一定有值: 兜底结果被丢弃时是 ``rescue_conflict`` / ``rescue_unsure`` (一致维度不足两个时冲突维度是空的, 只有理由与 ``agree`` 能说明);
    文件时长 / 用户文件证据排除的写 ``basis``; 都没有的站间核对排除写 ``source_conflict``. 以前只存冲突项, 比不出冲突的排除标记成了空的 (Q? N 个快照).
    """
    reason = (
        getattr(exclusion, "reason", None)
        or exclusion.basis
        or ("source_conflict" if exclusion.conflicts_with else None)
    )
    out: dict[str, Any] = {
        "site": exclusion.site,
        "conflicts_with": list(exclusion.conflicts_with),
        "dimensions": list(exclusion.dimensions),
        "main_sites": list(exclusion.main_sites),
        "reason": reason or "unspecified",
    }
    if exclusion.basis:
        out["basis"] = exclusion.basis
    if exclusion.comparisons:
        out["comparisons"] = {k: {kk: list(vv) for kk, vv in v.items()} for k, v in exclusion.comparisons.items()}
    if agree := getattr(exclusion, "agree", None):
        out["agree"] = list(agree)
    return out


def _without_sites(field_priority: FieldPriority, sites: Collection[SourceName]) -> FieldPriority:
    """各字段的站点顺序去掉 ``sites``; 没有要去掉的站时原样返回."""
    drop = {str(site) for site in sites}
    if not drop:
        return field_priority
    return {field: [site for site in field_priority[field] if str(site) not in drop] for field in ALL_FIELDS}


def _site_names(nodes: Sequence[FetchNode]) -> list[str]:
    """节点去重后的站名 (同站多个语言节点合一), 保持首次出现顺序."""
    return list(dict.fromkeys(node.site for node in nodes))


def _site_names_of_keys(state: ExecutionState, keys: Sequence[SourceKey]) -> list[str]:
    by_key = {node.cache_key: node.site for node in state.skipped_by_prefix}
    return list(dict.fromkeys(by_key.get(key, key) for key in keys))


def actor_completeness_warnings(
    raw: Mapping[str, Mapping[str, Any]],
    final_source: str | None = None,
    final_count: int | None = None,
    primary_names: Sequence[str] | None = None,
) -> list[str]:
    """演员名单可能被站点截断时返回「演员可能不全」提示, 否则空列表.

    javlibrary 每部最多只列 10 人: 快照 (``raw``) 里有 javlibrary 恰为 10 人的来源, 且最终名单不比 10 人更长
    (``final_count`` 未给出时按不更长算) 就提示 —— 不论它有没有被采用: 只有它给演员, 它是超集来源,
    或者它没被采用而别的来源名单也不超过 10 人, 都可能漏人. 链上的 javbus / javdb 等来源本就参与取值,
    所以这里只做标记, 不另发补查请求.
    """
    cap = JAVLIBRARY_ACTOR_DISPLAY_CAP
    capped = [key for key, data in raw.items() if is_capped_javlibrary(key, data.get("actors") or [])]
    # 与主选名单零交集的 javlibrary 是误配 (不参与取值), 不提示.
    if primary_names:
        capped = [
            key
            for key in capped
            if lists_overlap(primary_names, [a.get("name", "") for a in raw[key]["actors"]]) or key == final_source
        ]
    if not capped or (final_count is not None and final_count > cap):
        return []
    others = [key for key, data in raw.items() if data.get("actors") and key not in capped]
    if not others:
        return [f"演员可能不全: 只有 {capped[0]} 给出演员且恰为 {cap} 人, 该站每部最多只列 {cap} 位"]
    used = f"名单取自 {final_source}" if final_source is not None else "名单取自其它来源"
    return [f"演员可能不全: {capped[0]} 恰为 {cap} 人 (该站每部最多只列 {cap} 位), {used}"]


def _unique_exclusions(excluded: Mapping[SourceKey, SiteExclusion]) -> list[SiteExclusion]:
    """按站去重 (同站多个语言节点共用一条排除), 保持首次出现顺序."""
    seen: dict[str, SiteExclusion] = {}
    for exclusion in excluded.values():
        seen.setdefault(exclusion.site, exclusion)
    return list(seen.values())


def _resolved_scalar_count(result: AggregatedMetadata) -> int:
    return sum(1 for field in SCALAR_FIELDS if field in result.field_sources)


@dataclass
class ExecutionState:
    number: str

    fetched: dict[SourceKey, MediaMetadata | None] = _f(default_factory=dict)
    snapshots: Mapping[SourceKey, dict] = _f(default_factory=dict)
    """(fork) 传进来的库内快照 (没取到的站取日期、记链接时用)."""
    observations: list[SiteObservation] = _f(default_factory=list)
    """第一层观测: 真请求成功拿到快照的节点 (缓存复用的不收; 被排除 / held 的也收, 判定归第二层)."""
    attempts: list[FetchAttempt] = _f(default_factory=list)
    """第一层观测: 真请求没产出可用快照的节点 (没找到 / 与线索对不上 / 出错)."""
    failed: list[SourceKey] = _f(default_factory=list)
    actor_identity: dict[str, ActorEntity] = _f(default_factory=dict)
    """演员名 → 演员库里按展示名 / 别名命中的实体 (id 与已知性别); 没有演员库的场合为空."""
    primary_actors: list[str] = _f(default_factory=list)
    """合并前主选来源的原始名单 (身份审核看「演员有没有交集」用它, 不用合并后的名单)."""
    primary_actor_source: SourceKey | None = None
    """(fork) 合并演员名单时的主选来源."""
    actor_sources: dict[str, list[str]] = _f(default_factory=dict)
    """合并时补入的人 → 给出他的来源."""
    actor_merge_warnings: list[str] = _f(default_factory=list)
    """演员合并遇到分不清的情形时记下的提示."""
    field_notes: dict[str, list[str]] = _f(default_factory=dict)
    """字段 → 取值原因 (进 ``AggregateResult.field_notes``): 日文口径字段只有罗马字候选时记 ``romanized_only:<来源>``; 系列取值跳过版本标记型系列时记 ``edition_label:<来源>``."""
    sites_queried: list[SourceKey] = _f(default_factory=list)
    result: AggregatedMetadata = _f(default_factory=lambda: AggregatedMetadata(number=""))
    excluded: dict[SourceKey, SiteExclusion] = _f(default_factory=dict)
    """站级身份核对排除的节点. ``fetched`` 仍保留它们的结果 (``raw`` 快照要复用), 取值一律走 ``usable``."""
    main_sites: tuple[str, ...] = ()
    """第一段核对定下的主群, 第二段新站拿它做比对."""
    first_site: str | None = None
    """第一段里路由顺序第一个有结果的站."""
    identity_frozen: bool = False
    """第一段没能定下主群 (平票 / 权威之间冲突): 第二段不再做排除."""
    anchor_doubted: bool = False
    """主群的锚被质疑: 第二段的权威站与锚判为不同片而撤销了已定的排除 (``_reopen_exclusions``). 与「只是有权威站降级而没定下」不同, 前者主群里的站也不可信 (系列闸)."""
    judged: bool = False
    """用户文件的证据已在第一段做过处置 (胜出或 held): 之后的新站先与它比, 权威站不撤销它定下的排除."""
    deferred: dict[str, SiteExclusion] = _f(default_factory=dict)
    """第一段推迟确定排除的站 (单权威锚 + 聚合站扎堆, 已记成存疑): 第二段权威站与锚同一片时改成确定排除."""
    disputed: dict[str, SiteExclusion] = _f(default_factory=dict)
    """存疑而没有排除的站 (按站名): 取值与 raw 照旧, 只记身份待审."""
    witness: FileWitness | None = None
    """用户文件的证据 (旧 NFO / 锁定值 / 文件时长 / 用户确认), 由调用方从库里构建; 没有时站级核对只看站与站."""
    demoted: dict[SourceKey, SiteExclusion] = _f(default_factory=dict)
    """同作品、不同商品的节点 (片长与文件差很远、其余维度对得上或比不出): 取值时商品字段排到最后 (别的站都没有值才用它)."""
    image_barred: dict[SourceKey, SiteExclusion] = _f(default_factory=dict)
    """非权威站与主群有硬冲突又没有正面印证的节点: 图片 / 剧照 / 预告不进候选表, 文字字段照常."""
    duration: dict[str, DurationRelation] = _f(default_factory=dict)
    """每个站的片长与文件时长的关系 (文件时长未知时为空)."""
    phase1_done: bool = False
    """第一段完整核对已做过 (之后的新站先过文件时长初筛)."""
    released_invalid: dict[str, list[str]] = _f(default_factory=dict)
    """放行记录失效的站 → 冲突的维度 (站点换成了别的片): 调用方据此把待审转回待确认."""
    witness_report: WitnessReport | None = None
    """第一段核对时用户文件证据的判定; 第二段新站按它处置 (胜出 => 对立的新站排除; 定不下 => 对立的新站 held)."""
    held: dict[SourceKey, SiteExclusion] = _f(default_factory=dict)
    """用户文件证据定不下时与它判为不同片的节点, 以及与主群没有任何正面一致的非权威站 (``no_positive_match``): 不排除 (快照与 raw 照留),
    但不给任何字段供值, 也不进共演补充 (取值走 ``usable``)."""
    reissue: dict[SourceKey, SiteExclusion] = _f(default_factory=dict)
    """再贩页 (同片、不同发行, 见 ``Judgement.reissue`` / ``NewSites.reissue``): 版次按再版处理 (发售日等商品级字段让位)."""
    disagreements: list[dict[str, Any]] = _f(default_factory=list)
    edition_facts: EditionFacts = _f(default_factory=EditionFacts)
    """(fork) 用户文件的版次事实 (片长 / 分辨率 / 文件名), 见 ``edition_decision``."""
    edition: EditionDecision | None = None
    """(fork) 各快照的版次与商品级字段该取的版次 (``_refresh_editions`` 按已取到的快照重算)."""
    release_review: ReleaseReview | None = None
    """(fork) 选定的发售日只有一个独立来源、别的来源与它分歧 (``release_dates.pick_dates``): 待人工审."""
    consensus_notes: dict[SourceKey, dict[str, Any]] = _f(default_factory=dict)
    """(fork) 跨站一致性核对对各站做的处置 (``stale.CONSENSUS_MARK`` 的内容), 写进快照的 ``_consensus`` 标记."""
    stale_fallback: set[SourceKey] = _f(default_factory=set)
    """本次重新请求失败、退回使用库里旧快照 (带 ``_stale`` 的失败类快照) 的节点; 库里保留旧快照并更新标记."""
    circuit_skipped: set[SourceKey] = _f(default_factory=set)
    """被登录熔断跳过的节点键: 没发请求, 不算失败, 但任务摘要里仍列出 (outcome ``login_required`` / ``circuit_open``)."""
    skip_reasons: dict[str, str] = _f(default_factory=dict)
    """没发请求的站名 → 原因 (``circuit_open`` / ``account_suspended`` / ``budget_exhausted`` / ``on_demand_not_triggered``), 进 ``AggregateResult.skip_reasons``."""
    on_demand_sites: frozenset[str] = frozenset()
    """按需站 (``SiteConfig.on_demand``): 在第三段按触发条件请求, 没触发时快照冻结原样保留."""
    on_demand_late_sites: frozenset[str] = frozenset()
    """(fork) 放到第三段第二轮的按需站 (``SiteConfig.on_demand_late``, 是 ``on_demand_sites`` 的子集), 见 ``on_demand_gate``."""
    remaster_unlisted: set[str] = _f(default_factory=set)
    """(fork, Q559) 版次在兜底站取数之后才认出是另一版重制、链接和编号没照记的快照键."""
    frozen_sites: set[str] = _f(default_factory=set)
    """这次没发请求的站名 (只补抓别的站 / 登录熔断跳过): 库里这些站的快照与 ``_stale`` 标记原样保留, 不打任何标记."""
    rejudged_keys: set[str] = _f(default_factory=set)
    """(fork) 离线重判时去掉旧 ``_identity`` 标记重新核对过的快照键 (``rejudge_identity_marks``), 进 ``AggregateResult.rejudged_keys``."""
    legacy_rejudged: dict[SourceKey, dict] = _f(default_factory=dict)
    """(fork) 没进聚合、单独重判过的旧格式标记快照 (``_rejudge_legacy_marks``): 键 -> 去掉标记或换上新标记的快照, 进 ``identity_raw``."""
    clue_mismatch: set[SourceKey] = _f(default_factory=set)
    """结果与 hint (年份 / 片商 / 演员 / 标题线索) 对不上、按没找到处理的节点; 库里它们的旧快照保留并标 ``clue_mismatch``."""
    undecided: set[SourceKey] = _f(default_factory=set)
    """同号有几部片、来源挑不出这次要的哪一部 (``crawlers.same_number.report_undecided``) 的节点: 这次不供值, 也不退回旧快照 (它可能是
    另一部片); 库里它们的旧快照保留并标 ``_stale.reason = ambiguous``."""
    routed_out: list[str] = _f(default_factory=list)
    """被番号路由剔除的来源 (站名, 每次判定一条): 每部片的 ``fetch plan`` 汇总里列出."""
    skipped_by_prefix: list[FetchNode] = _f(default_factory=list)
    """被番号前缀路由跳过的专属站节点 (只记「按前缀路由」的来源; 官网集群等按别的条件跳过的不记)."""
    fallback_sites: list[SourceKey] = _f(default_factory=list)
    """兜底放行的节点 (缓存键): 其它来源全无可用结果时对 ``skipped_by_prefix`` 补查的那一轮."""
    fallback_hits: list[SourceKey] = _f(default_factory=list)
    """兜底放行后取到结果 (且番号核对通过) 的节点."""
    rescue_requested: list[SourceKey] = _f(default_factory=list)
    """第三段 (兜底来源 rescue, 与上面的「兜底放行」不是一回事) 本次请求过的节点."""
    rescue_accepted: list[SourceKey] = _f(default_factory=list)
    """第三段里通过身份核对且确实补上了字段的节点."""
    rescue_candidates: list[RescueCandidate] = _f(default_factory=list)
    """第三段里通过身份核对、等交叉验证后采用的兜底结果 (按请求顺序)."""
    unverified: dict[SourceKey, tuple[FetchNode, MediaMetadata]] = _f(default_factory=dict)
    """(fork, Q579) 没有参照、也没凑够独立佐证的兜底结果: 任何字段都不取它 (``usable``), 只留快照等身份待审;
    后一轮取到能与它互相印证的结果时重新一起核对."""
    rescue_reports: dict[SourceKey, RescueSiteReport] = _f(default_factory=dict)
    """每个兜底站这一次的结果 (采用 / 丢弃原因 / 没查到 / 跳过原因)."""
    rescue_notes: list[dict[str, Any]] = _f(default_factory=list)
    """第三段提示: 单一来源 / 演员互相矛盾 / 字段分歧."""
    rescue_field_sources: dict[str, list[SourceKey]] = _f(default_factory=dict)
    """第三段补上的字段 → 给出被采用值的兜底来源键."""
    costar_supplement: bool = True
    """名单不空时是否也请第三段核实并补充漏掉的共演 (``scraping.costar_supplement``); 关闭时不为共演请求兜底站."""
    costar_narrow: bool = True
    """(fork) 共演缺口触发的第三段少走一次 (``scraping.costar_gap_narrow``, 见 ``costar_gate``)."""
    agreed_cast: list[list[str]] = _f(default_factory=list)
    """(fork) 让第三段提前停下的那两份一致名单 (非男); 没有停下为空."""
    series_census: SeriesCensus | None = None
    """(fork) 库里的系列 / 片名统计 (``series_gate.SeriesCensus``): 系列闸的跨片佐证."""
    series_pending: dict[SourceKey, PendingSeries] = _f(default_factory=dict)
    """(fork, 12-21 补认第一部) 第三方给的系列名与官方同名系列只有 1 项相似点的候选: 值不取, 转人工审 (``_rule_reviews``)."""
    maker_lexicon: MakerLexicon | None = None
    """(fork) 库里已有的片商 / 发行商写法 (``maker_composite``): 复合写法「品牌/上级」拆分时确认后段是一家片商用."""
    costar_record: bool = True
    """前两段只有单个站点组列了的共演是否记成待审 (``state.costars``). 与 ``costar_supplement`` 分开: 设置关闭时也记 (不请求兜底站),
    只有演员字段被用户锁定时才不记, 不让多出来的人无声消失 (Q178)."""
    official_cast_min_groups: int = 0
    """官方出演者栏对影片演员名单的核对 (``official_cast.reconcile_official_cast``): 库里有、官方没有的演员至少被几个非官方独立来源组列出才保留; 0 = 不核对 (设置 ``identity_official_extra_min_groups``)."""
    mixed_credits: Mapping[str, frozenset[str]] = _f(default_factory=dict)
    """(fork) 本片不能只凭混页署名来认的名字: 身份比对键 → 那张混页所在的站 (``_without_mixed_credits``)."""
    split_pairs: tuple[SplitPair, ...] = ()
    """(fork) 本片挂着其中一位的拆人记录: 两位各自的身份比对键 (``_holds_split_seat`` / ``_restore_split_seats``)."""
    suppressed_costars: tuple[str, ...] = ()
    """用户撤回过的补入共演 (名字): 不再补, 也不再进待审."""
    approved_costars: tuple[str, ...] = ()
    """用户在待审里采纳的共演 (名字): 来源里有他就补进名单, 不再要求两个独立来源."""
    costar_triggered: bool = False
    """本次第三段是因共演缺口 (``costar_gap``) 触发的, 或名单里还缺用户采纳过的人."""
    rescue_leftovers: bool = False
    """(fork) 名单整份由兜底来源按多数补上 (``consensus_actors`` 至少两份名单) 之后, 共演补充接着判只有一份名单列了的人: 记待审或按演员页作品表补入,
    不让他们无声消失 (与前两段的名单同一口径)."""
    costar_approved_missing: bool = False
    """用户采纳过的人不在名单里 (要靠第三段找回来): 此时存档站也照常请求, 他可能就是从存档来源采纳的."""
    trans_reviews: list[str] = _f(default_factory=list)
    """变性题材片里标男、没确认是男优的人 (名单里保留, 转待审)."""
    male_disputes: list[MaleDispute] = _f(default_factory=list)
    """一个来源标男、另一个来源列为女演员的人 (名单里保留, 转待审)."""
    costars: list[dict[str, Any]] = _f(default_factory=list)
    """名单之外的非男共演的处置 (``rescue.costar_entry``): 已补入 / 待审."""
    replaced_costars: list[dict[str, Any]] = _f(default_factory=list)
    """第三段补齐来源后才换掉的单站写法的待审行 (``_supplement_costars``), 与 ``held_costars`` 一起并进 ``costars``."""
    held_costars: list[dict[str, Any]] = _f(default_factory=list)
    """主合并时拿掉的单站名字 (单站短名 / 被已知实体替换的单站写法) 的待审行; ``_resolve_actors`` 每次重算, 出结果时并进 ``costars`` (``_all_costars``)."""
    unsettled_costars: list[dict[str, Any]] = _f(default_factory=list)
    """名单里同名异人、本片证据定不出实体、各站写法又不同的人 (``ActorMerge.unsettled``) 的指认待审行: 名字留在名单里, 待审行照记
    (``_all_costars`` 不因「已在名单里」去掉它); ``_resolve_actors`` 每次重算."""
    official_held: list[str] = _f(default_factory=list)
    """(fork) 主合并后按片名人数与完整官方名单转待审的名字 (``_hold_merged_by_official_count``): 待审行在 ``held_costars``;
    找共演缺口与补入候选时不再列他们 (结果不会变, 不为他们请求第三段). ``_resolve_actors`` 每次重算."""
    cast_pages: list[PagePerson] = _f(default_factory=list)
    """(fork, Q336) 收尾裁定读到的资料页列了本片的人 (没裁定就没读, 为空)."""
    borrowed_cast: list[tuple[str, list[FilmActor]]] = _f(default_factory=list)
    """(fork, Q338 / Q340) 本体各站都没有演员时借来的名单与出处 (``_borrow_cast``)."""
    ruled_costars: list[dict[str, Any]] | None = None
    """(fork) 收尾裁定 (``_rule_cast``) 之后的共演记录; 没裁定过为 ``None``."""

    @property
    def usable(self) -> dict[SourceKey, MediaMetadata | None]:
        """取值用的结果视图: 被排除与 held 的节点记成空结果 (键仍在, 不会中断字段链)."""
        views = {
            key: (None if key in self.excluded or key in self.held or key in self.unverified else data)
            for key, data in self.fetched.items()
        }
        return _without_mixed_credits(views, self.mixed_credits)

    @property
    def demoted_keys(self) -> set[SourceKey]:
        """商品级字段排到最后的节点: 同作品、不同商品 (``demoted``) 加上版次与文件不同的 (``edition.demoted``)."""
        return set(self.demoted) | (self.edition.demoted if self.edition is not None else set())

    @property
    def witness_decided(self) -> bool:
        """用户文件的证据已经对第一段做过处置 (胜出): 第二段新站按它处置, 第二段权威站不撤销已定的排除."""
        return self.witness_report is not None and self.witness_report.decision in OVERRIDE_DECISIONS

    def __post_init__(self):
        if not self.result.number:
            self.result = AggregatedMetadata(number=self.number)


SplitPair = tuple[frozenset[str], frozenset[str]]
"""(fork) 拆开的两位各自的名字 (身份比对键)."""


def _without_mixed_credits(
    views: dict[SourceKey, MediaMetadata | None], mixed: Mapping[str, frozenset[str]]
) -> dict[SourceKey, MediaMetadata | None]:
    """(fork) 拆人时认定混了两个人的演员页, 它所在站的片页署这页的名字说明不了是谁: ``mixed`` 里的名字没有别的独立来源署过时,
    各来源的演员名单都去掉它 (只改取值视图, 原始快照不动)."""
    if not mixed:
        return views
    backed: set[str] = set()
    for key, data in views.items():
        site = key.split(":", 1)[0]
        if data is None or site in NON_INDEPENDENT_SITES:
            continue
        backed.update(found for actor in data.actors if site not in mixed.get(found := _credit_key(actor.name), {site}))
    gone = set(mixed) - backed
    return {
        key: data
        if data is None or not any(_credit_key(a.name) in gone for a in data.actors)
        else data.model_copy(update={"actors": [a for a in data.actors if _credit_key(a.name) not in gone]})
        for key, data in views.items()
    }


def _credit_key(name: str) -> str:
    return identity_key(credit_parts(name)[0]) if name else ""


def _other_halves(state: ExecutionState, key: str) -> frozenset[str]:
    """(fork) 本片上与 ``key`` 这个名字拆开的另一位的身份比对键; 与本片的拆分无关时为空."""
    out: set[str] = set()
    for first, second in state.split_pairs:
        if key in first:
            out |= second
        elif key in second:
            out |= first
    return frozenset(out)


def _holds_split_seat(state: ExecutionState, name: str, lists: Iterable[Sequence[str]]) -> bool:
    """(fork) 本片挂着拆开的一位, 现在各来源只写另一位的名字、没有一份写她: 那个位置就是凭这个名字挂上的, 拆开后归这个名字的主人.
    新条目在库里只有按官方编号搬过去的几部, 它们的年代代表不了这个人, 不能凭年代把人从名单上去掉."""
    others = _other_halves(state, _credit_key(name))
    return bool(others) and not any(_credit_key(n) in others for names in lists for n in names)


def _restore_split_seats(state: ExecutionState) -> None:
    """(fork) 名单来源署的混页名字不取 (``_without_mixed_credits``), 别的来源证实的另一位是补进来的, 排在末位: 放回这个来源原来写
    那个名字的座次. 名单来源取合并时的主选 (名单按它的次序起头; 超集来源只补人), 没合并过的取名单字段的来源."""
    if not state.split_pairs:
        return
    source = state.primary_actor_source or state.result.field_sources.get(MetadataField.ACTORS, "").split(",")[0]
    data = state.fetched.get(source) if source else None
    if source is None or data is None:
        return
    site = source.split(":", 1)[0]
    listed = [a for a in data.actors if a.gender is not ActorGender.MALE]
    written = {_credit_key(a.name) for a in listed}
    for index, credit in enumerate(listed):
        key = _credit_key(credit.name)
        others = _other_halves(state, key)
        actors = state.result.actors
        if site not in state.mixed_credits.get(key, ()) or others & written:
            continue
        if any(_credit_key(a.name) == key for a in actors):
            continue
        found = next((a for a in actors if _credit_key(a.name) in others), None)
        if found is None:
            continue
        rest = [a for a in actors if a is not found]
        seats = [i for i, a in enumerate(rest) if a.gender is not ActorGender.MALE]
        at = seats[index] if index < len(seats) else len(rest)
        state.result.actors = [*rest[:at], found, *rest[at:]]


_SEEN_GRAPHS: set[str] = set()
"""已经完整写进日志的抓取图 (按内容指纹): 同一张图只写一次, 之后每部片的汇总只带指纹."""


def _log_fetch_plan(
    graph: FetchGraph,
    state: ExecutionState,
    plan: Mapping[str, list[str]],
    rescue_sites: Collection[SourceName],
    rescue_fields: Mapping[str, Collection[MetadataField]] | None,
) -> None:
    """每部片一行 INFO 汇总 (原来是 ``fetch graph built`` / ``fetch phases`` / ``source skipped by number routing`` 三种 DEBUG 记录, 约占日志一半):
    抓取图的指纹 (完整的图在第一次出现时单写一条 ``fetch graph defined``)、两段各取哪些节点、被番号路由剔除的站、兜底站与它们要补的字段."""
    text = str(graph)
    graph_id = hashlib.sha1(text.encode(), usedforsecurity=False).hexdigest()[:10]
    if graph_id not in _SEEN_GRAPHS:
        _SEEN_GRAPHS.add(graph_id)
        current().info("fetch graph defined", graph_id=graph_id, graph=text)
    current().info(
        "fetch plan",
        graph_id=graph_id,
        first=plan["first"],
        second=plan["second"],
        routed_out=sorted(set(state.routed_out)),
        rescue_sites=[str(site) for site in rescue_sites],
        rescue_fields={name: sorted(str(f) for f in fields) for name, fields in (rescue_fields or {}).items()},
    )


async def execute_graph(
    graph: FetchGraph,
    crawlers: Mapping[str, CrawlerLike],
    query: SearchQuery,
    db_cache: Mapping[SourceKey, dict] | None = None,
    on_progress: ProgressCallback | None = None,
    deferred_sites: frozenset[SourceName] = frozenset(),
    load_rules: LoadRules | None = None,
    rescue_sites: Collection[SourceName] = (),
    rescue_fields: Mapping[str, Collection[MetadataField]] | None = None,
    load_actor_identity: LoadActorIdentity | None = None,
    costar_supplement: bool = True,
    costar_record: bool = True,
    suppressed_costars: Collection[str] = (),
    official_cast_min_groups: int = 0,
    approved_costars: Collection[str] = (),
    check_costar_identity: CheckCostarIdentity | None = None,
    witness: FileWitness | None = None,
    on_demand_sites: Collection[SourceName] = (),
    on_demand_late_sites: Collection[SourceName] = (),  # (fork) 第三段第二轮的按需站
    costar_narrow: bool = True,  # (fork) 共演缺口触发的第三段少走一次 (``costar_gate``)
    maker_lexicon: MakerLexicon | None = None,  # (fork)
    series_census: SeriesCensus | None = None,  # (fork)
    load_cast_pages: LoadCastPages | None = None,  # (fork)
    load_source_cast: LoadSourceCast | None = None,  # (fork, Q340)
    mixed_credits: Mapping[str, frozenset[str]] | None = None,  # (fork)
    split_pairs: Sequence[SplitPair] = (),  # (fork)
    edition_tolerance: EditionTolerance = DEFAULT_TOLERANCE,  # (fork)
) -> ExecutionState:
    """两段并发请求; 段间给声明来源注入已定值单源字段与第一段已抓到的图片地址, 全部结束后按字段链拼接多源字段."""
    snapshots = db_cache or {}
    state = ExecutionState(
        snapshots=snapshots,
        number=query.number,
        costar_supplement=costar_supplement,
        costar_narrow=costar_narrow,  # (fork)
        maker_lexicon=maker_lexicon,
        series_census=series_census,
        costar_record=costar_record,
        suppressed_costars=tuple(suppressed_costars),
        mixed_credits=mixed_credits or {},
        split_pairs=tuple(split_pairs),
        official_cast_min_groups=official_cast_min_groups,
        approved_costars=tuple(approved_costars),
        witness=witness,
        edition_facts=EditionFacts(
            seconds=query.file_duration.seconds if query.file_duration is not None else None,
            height=query.file_height,
            name=query.file_path or query.bound_file_path,
            tolerance=edition_tolerance,
        ),
        on_demand_sites=frozenset(str(site) for site in on_demand_sites),
        on_demand_late_sites=frozenset(str(site) for site in on_demand_late_sites)
        & frozenset(str(site) for site in on_demand_sites),
    )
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
    plan = {"first": [node.cache_key for node in first], "second": [node.cache_key for node in second]}

    queried: set[tuple[FacetKind, str]] = set()
    await _fetch_phase(state, first, query, crawlers, snapshots, None)
    await _load_identity_names(load_actor_identity, state, first)
    _check_identity(graph, state, first, crawlers)
    rules = await _load_rules(load_rules, graph, state, queried)
    await _load_actor_identity(load_actor_identity, graph, state)
    _resolve_scalars(graph, state, rules)
    await _report_progress(on_progress, state, first, field_total)

    if second:
        # 链上未执行的节点会中断对应字段, 第二段结果不会被段间解析抢先定值.
        partial = copy.deepcopy(state.result)
        # 段间图片地址只装配第一段节点: 第二段贡献尚未取得, 它在链上的位置也无从预知.
        _assemble_url_fields(
            graph,
            state.usable,
            partial,
            cache_keys={node.cache_key for node in first},
            demoted=state.demoted_keys,
            barred=state.image_barred,
        )
        if not partial.title:
            # (fork) 标题链上排在前面的来源可能也在第二段 (默认链里的 ``official``), 第一段取标题到它就中断, 后面第一段来源
            # 已经给出的片名进不了 ``state.result``. 第二段按片名检索的来源 (``sod_select``) 要靠它, 所以只补进给第二段看的 ``partial``,
            # 不影响最终取值. 旧 NFO 的片名不拿来当判断依据.
            partial.title = _first_phase_title(graph, state, {node.cache_key for node in first})
        await _fetch_phase(state, second, query, crawlers, snapshots, partial)
        await _load_identity_names(load_actor_identity, state, second)
        if _check_identity(graph, state, second, crawlers):
            # 第二段的权威站与第一段锚定的主群冲突: 第一段的排除全部转为存疑, 第一段已定的标量按全部结果重新取值.
            state.result = AggregatedMetadata(number=state.number)
            state.field_notes.clear()
        # 第二段新增的名字单独补查; 第一段已定值的字段不再取值, 不重复查.
        rules = await _load_rules(load_rules, graph, state, queried, base=rules)
        await _load_actor_identity(load_actor_identity, graph, state)
        _resolve_scalars(graph, state, rules)
        await _report_progress(on_progress, state, second, field_total)

    rules = await _same_number_consensus_round(
        graph, state, query, crawlers, snapshots, first, second, load_rules, load_actor_identity, queried, rules
    )
    _report_missing_snapshots(graph, state, query)

    fallback_nodes = _fallback_candidates(state, query, crawlers)
    if fallback_nodes:
        rules = await _fallback_round(
            state,
            fallback_nodes,
            graph,
            query,
            crawlers,
            snapshots,
            deferred,
            load_rules,
            load_actor_identity,
            queried,
            rules,
        )
        await _report_progress(on_progress, state, fallback_nodes, field_total)

    _log_fetch_plan(graph, state, plan, rescue_sites, rescue_fields)
    _assemble_aggregate_fields(graph, state)
    # 按需站前两段只用了旧快照 (记成冻结); 第三段可能请求它, 先解冻, 没请求的由 ``_freeze_unrequested_on_demand`` 重新冻结.
    state.frozen_sites -= state.on_demand_sites
    await _guarded_rescue(
        graph,
        state,
        query,
        crawlers,
        snapshots,
        rescue_sites,
        load_rules=load_rules,
        queried=queried,
        rules=rules,
        rescue_fields=rescue_fields,
        on_progress=on_progress,
        field_total=field_total,
        load_actor_identity=load_actor_identity,
        check_costar_identity=check_costar_identity,
    )
    if _REJUDGE_MARKS.get():  # (fork) 放在读快照标记的收尾步骤之前
        try:
            snapshots = await _rejudge_legacy_marks(graph, state, query, snapshots, load_actor_identity)
        except Exception:
            current().exception("legacy identity mark rejudge failed", number=query.number)
    await _borrow_cast(graph, state, load_source_cast)  # (fork, Q338 / Q340) 放在收尾裁定之前
    other_film = _other_film_sites(graph, state, snapshots)  # (fork)
    await _rule_cast(  # (fork) 出演名单与共演待审的收尾裁定
        state, load_actor_identity, load_cast_pages, other_film, _excluded_cast(state, snapshots, other_film)
    )
    _restore_split_seats(state)  # (fork)
    _fill_foreign_only_plot(graph, state)  # (fork)
    title_chain = graph.field_chains.get(MetadataField.TITLE, [])
    _complete_truncated_title(title_chain, state, snapshots)  # (fork) 各段都取完了才比
    _freeze_unrequested_on_demand(state, snapshots)
    _add_archived_mgs_score(state, snapshots)  # (fork)
    _add_dmm_trailers_from_rescue(state, snapshots)  # (fork)
    _keep_stored_refs(state, snapshots)  # (fork)
    _fill_actor_genders(state.result, _gender_sources(state))
    state.disagreements = find_field_disagreements(
        state.result,
        [(node.site, node.cache_key) for node in graph.nodes],
        normalize_makers(state.usable, state.maker_lexicon).views,
        state.actor_identity,
        # (fork) 商品级字段只与同版次的站比, 片长与文件贴合时不记
        kinds=state.edition.kinds if state.edition is not None else None,
        demoted=state.demoted_keys,
        file_minutes=state.edition_facts.seconds / 60 if state.edition_facts.seconds else None,
    )
    state.disagreements.extend(_release_review_disagreements(state))
    if state.disagreements:
        current().info(
            "field disagreements recorded",
            number=query.number,
            fields=[item["field"] for item in state.disagreements],
        )
    return state


SKIPPED_IDENTITY_COOLING_DETAIL = (
    "站点跳过 (_identity+冷却): 上次判为另一部片或身份未定, 且仍在失败冷却期内, 本次不请求也不复用旧快照"
)
"""``retry_decision`` 返回 ``skip`` 时任务摘要里这个站的说明 (结果记 ``failed``、不带失败原因, 不算「确定没有」)."""


#: 通用站的这两种失败是「站点确实没有这部」的确定答复; 网络 / 过盾 / 年龄验证 / 限流等是「没问成」, 不能据此断定前缀表漏了.
_DEFINITE_MISS = frozenset({FailureReason.NOT_FOUND, FailureReason.NO_USABLE_METADATA})


def _has_definite_miss(state: ExecutionState) -> bool:
    """已查询的站里是否至少有一个给出了确定的「没有」. 当前没有任务记录器 (拿不到失败原因) 时按有处理.

    统计的是所有查过的站, 不只通用站: r18dev 这类本地库断网时也会答「没有」, 所以它单独不足以说明
    网络是通的; 这条只是排除「全部是网络 / 过盾 / 年龄验证类错误」的情形, 不是网络可用的证明.
    """
    if get_recorder() is None:
        return True
    return any(
        row.outcome is SiteOutcomeKind.FAILED and row.reason in _DEFINITE_MISS and not row.fallback_route
        for row in current().site_outcomes(include_unqueried=True)
    )


def _fallback_candidates(
    state: ExecutionState, query: SearchQuery, crawlers: Mapping[str, CrawlerLike]
) -> list[FetchNode]:
    """要兜底放行的节点; 不满足条件返回空列表 (并记一条日志说明为什么没放行).

    条件: 有按前缀被跳过的专属站; 所有来源都没有可用结果; 番号取得出前缀 (取不出多半不是厂牌番号, 放出去只会乱搜);
    已查询的站 (含 r18dev 这类本地库) 至少有一个给出确定的「没有」 (全是网络 / 过盾类错误时不是前缀表的问题); 站点设置没关兜底.
    """
    if not state.skipped_by_prefix or any(state.usable.values()):
        return []
    if not number_prefixes(query.number):
        current().info("fallback route skipped: number has no prefix", number=query.number)
        return []
    if not _has_definite_miss(state):
        current().info("fallback route skipped: no definite miss from generic sources", number=query.number)
        return []
    nodes: list[FetchNode] = []
    for node in state.skipped_by_prefix:
        crawler = crawlers.get(node.site)
        if not isinstance(crawler, FallbackCrawler) or crawler.fallback_enabled():
            nodes.append(node)
    return nodes


def _same_film_number(found: str | None, query: str) -> bool:
    """兜底站返回的番号与检索番号是否同一部: ``number_match`` 非 NONE, 或字母前缀与数值都相同 (站点补零写法)."""
    if not found:
        return False
    if number_match(found, query) is not NumberMatch.NONE:
        return True
    left, right = prefix_digits(found), prefix_digits(query)
    return left is not None and left == right


def _identity_excluded_only(snapshot: Mapping[str, Any]) -> bool:
    """快照是因站级核对判成「另一部片」被排除或搁置 (``_identity.state`` 为 ``excluded`` / ``held``, 后者如与主群没有正面一致的站)
    才要重新请求 (没有别的重取理由, 如 ``_stale`` 的失败 / 线索对不上)."""
    mark = snapshot.get(IDENTITY_MARK)
    return isinstance(mark, Mapping) and mark.get("state") in ("excluded", "held") and not is_stale(snapshot)


def _consensus_note(snapshot: Mapping[str, Any] | None) -> Mapping[str, Any]:
    """快照上的 ``_consensus`` 记录 (见 ``stale.CONSENSUS_MARK``); 没有为空."""
    note = snapshot.get(CONSENSUS_MARK) if isinstance(snapshot, Mapping) else None
    return note if isinstance(note, Mapping) else {}


def _report_missing_snapshots(graph: FetchGraph, state: ExecutionState, query: SearchQuery) -> None:
    """只读缓存的权威站没有快照、而缓存里已取到的站没有一个能证明文件的版本 (片长都差很远): 把缺快照的站记成「需要定向重刮」.

    文件是别的商品 (MGS 限定特典 / 加长版) 时, 只有这些站联网重取才可能证明; 离线重算不联网, 只留一条待重刮的记录 (规则见
    ``same_number_consensus.unproven_missing_sites``). 没有胜出的片, 线索为空."""
    fd = query.file_duration
    if fd is None or (state.witness is not None and state.witness.view is not None):
        return
    cache_only = _CACHE_ONLY_SITES.get() | state.frozen_sites
    missing = sorted(
        {
            node.site
            for node in graph.nodes
            if node.site in cache_only
            and node.site in AUTHORITATIVE_SITES
            and node.site not in state.on_demand_sites
            and state.fetched.get(node.cache_key) is None
            and not any(state.fetched.get(n.cache_key) is not None for n in graph.nodes if n.site == node.site)
        }
    )
    usable = state.usable
    # 旧 NFO 不是网上来源: 它的片长不能当「有站对得上文件」的证据, 它也不算胜出的站
    runtimes = [
        m.runtime for key, m in usable.items() if m is not None and key.split(":", 1)[0] not in NON_INDEPENDENT_SITES
    ]
    winners = sorted(
        {n.site for n in graph.nodes if usable.get(n.cache_key) is not None and n.site not in NON_INDEPENDENT_SITES}
    )
    for site in unproven_missing_sites(fd, runtimes, missing):
        report_refetch_deferred(site, winners)


def _same_winner(note: Mapping[str, Any], winner_key: Sequence[str]) -> bool:
    """上次记录的胜出那部片的站, 都还在这次胜出的站里 (同一部片; 重取过的站后来也加入了胜出一边时不算换了片)."""
    previous = note.get("winner")
    return isinstance(previous, list) and bool(previous) and set(previous) <= set(winner_key)


async def _same_number_consensus_round(
    graph: FetchGraph,
    state: ExecutionState,
    query: SearchQuery,
    crawlers: Mapping[str, CrawlerLike],
    snapshots: Mapping[SourceKey, dict],
    first: Sequence[FetchNode],
    second: Sequence[FetchNode],
    load_rules: LoadRules | None,
    load_actor_identity: LoadActorIdentity | None,
    queried: set[tuple[FacetKind, str]],
    rules: RulesByKind | None,
) -> RulesByKind | None:
    """(fork) 同号多部片: 几部片的片长都与文件对得上 (各站的版本合起来看) 时按独立站点组的多数定是哪一部, 选错片的站按它重取 (一轮).

    规则与理由见 ``same_number_consensus``. 重取只发给输的一边里能按证据挑片的来源, 用户手改过身份字段 (证据里有用户值) 时不做;
    重取到的结果取代原来的, 取不到 (或仍不是那部片) 就保留原结果. 有站换了结果后重做站级身份核对并重新取值."""
    fd = query.file_duration
    if fd is None or fd.seconds <= 0 or (state.witness is not None and state.witness.view is not None):
        return rules
    nodes = [node for node in graph.nodes if state.fetched.get(node.cache_key) is not None]
    with actor_entity_scope(state.actor_identity):
        views = build_views((node.site, state.fetched[node.cache_key]) for node in nodes)
        consensus = judge_consensus(views, fd)
    if consensus is None:
        return rules
    redo = [
        node
        for node in nodes
        if node.site
        in refetch_sites(consensus, lambda site: bool(getattr(crawlers.get(site), "picks_by_file_evidence", False)))
    ]
    hint = consensus_hint(
        [m for n in nodes if n.site in consensus.winner and (m := state.fetched[n.cache_key]) is not None]
    )
    winner_key = sorted(consensus.winner)
    # (fork) 已经按这部片的线索重取过的站不再重取 (记在快照的 ``consensus_refetch`` 上: 缓存模式反复刮削时不再白发请求);
    # 用户指定了详情页的站重取也只会取回那一页, 同样不重取.
    tried = [
        n
        for n in redo
        if _same_winner(note := _consensus_note(snapshots.get(n.cache_key)), winner_key)
        and note.get("result") in ("replaced", "kept")
    ]
    pinned_by_user = [n for n in redo if n not in tried and pinned_url(n.site) is not None]
    redo = [n for n in redo if n not in tried and n not in pinned_by_user]
    # (fork) 这次只读缓存的站 (离线重算 / 离线采用 / 只补抓别的站) 不能联网重取: 只记下「需要定向重刮」, 由用户批量提交那些站的重刮.
    # 只读缓存的站在 ``frozen_sites`` 里 (``_reuse_frozen`` 记的), 登录熔断跳过的站也是: 这次都没发请求.
    cache_only = _CACHE_ONLY_SITES.get() | state.frozen_sites
    needs_rescrape = [node for node in redo if node.site in cache_only]
    redo = [node for node in redo if node.site not in cache_only]
    current().info(
        "same number consensus",
        number=state.number,
        winner=list(consensus.winner),
        losers=list(consensus.losers),
        groups=consensus.groups,
        refetch=[node.site for node in redo],
        needs_rescrape=[node.site for node in needs_rescrape],
        already_tried=[node.site for node in tried],
        pinned_by_user=[node.site for node in pinned_by_user],
    )
    stamp = datetime.now(UTC).isoformat()
    redo_keys = {node.cache_key for node in redo}
    for key in {node.cache_key for node in nodes if node.site in consensus.losers} - redo_keys:
        # 没重取的输家 (上次已重取过 / 来源不能按证据挑片 / 用户指定了详情页): 上次的记录原样留着 (同一个胜出的片), 没有就记一条
        prior = _consensus_note(snapshots.get(key))
        state.consensus_notes[key] = (
            dict(prior)
            if _same_winner(prior, winner_key)
            else {
                "winner": winner_key,
                "year": hint.year if hint is not None else None,
                "result": "not_refetchable",
                "at": stamp,
            }
        )
    if hint is not None:
        for node in needs_rescrape:
            report_refetch_deferred(node.site, consensus.winner, hint)
    if hint is None or not redo:
        return rules
    before = {node.cache_key: state.fetched.get(node.cache_key) for node in redo}
    saved = (list(state.sites_queried), list(state.failed), set(state.clue_mismatch), set(state.undecided))
    pinned_query = copy.copy(query)
    pinned_query.hint = hint
    # (fork) 输家站的库内已核实商品 (preferred_ids) 指向的就是选错的那部片 (DMM 的 pinned 页先于线索, r18.dev 的 preferred_cid 先于线索): 重取时去掉.
    losers = {node.site for node in redo}
    if query.preferred_ids:
        pinned_query.preferred_ids = {k: v for k, v in query.preferred_ids.items() if k not in losers} or None
    fresh = {key: snap for key, snap in snapshots.items() if key not in before}
    await _fetch_phase(state, redo, pinned_query, crawlers, fresh, None)
    state.sites_queried, state.failed, state.clue_mismatch, state.undecided = saved
    changed = False
    for key, old in before.items():
        if state.fetched.get(key) is None:
            state.fetched[key] = old  # 重取没取到那部片: 保留原结果 (之后的站级核对照常处置)
            outcome = "kept"
        else:
            changed = True
            outcome = "replaced"
        state.consensus_notes[key] = {"winner": winner_key, "year": hint.year, "result": outcome, "at": stamp}
    if not changed:
        return rules
    for node in redo:
        if state.fetched.get(node.cache_key) is not before[node.cache_key]:
            current().info("same number consensus refetched", number=state.number, site=node.site)
    state.excluded.clear()
    state.disputed.clear()
    state.held.clear()
    state.reissue.clear()
    state.demoted.clear()
    state.image_barred.clear()
    state.deferred = {}
    state.main_sites = ()
    state.first_site = None
    state.identity_frozen = False
    state.anchor_doubted = False
    state.judged = False
    state.phase1_done = False
    state.witness_report = None
    state.duration.clear()
    state.released_invalid.clear()
    _check_identity(graph, state, first, crawlers)
    if second:
        _check_identity(graph, state, second, crawlers)
    state.result = AggregatedMetadata(number=state.number)
    state.field_notes.clear()
    rules = await _load_rules(load_rules, graph, state, queried, base=rules)
    await _load_actor_identity(load_actor_identity, graph, state)
    _resolve_scalars(graph, state, rules)
    return rules


async def _fallback_round(
    state: ExecutionState,
    nodes: list[FetchNode],
    graph: FetchGraph,
    query: SearchQuery,
    crawlers: Mapping[str, CrawlerLike],
    snapshots: Mapping[SourceKey, dict],
    deferred: set[str],
    load_rules: LoadRules | None,
    load_actor_identity: LoadActorIdentity | None,
    queried: set[tuple[FacetKind, str]],
    rules: RulesByKind | None,
) -> RulesByKind | None:
    """兜底放行: 其它来源都失败 / 无结果时, 对按番号前缀被跳过的专属站再试一次 (只一轮, 不再递归).

    前缀表是离线导出的, 新厂牌 / 新前缀不在表里时只靠前缀路由会静默漏刮. 放行的站仍走各自的限流.
    前缀路由本来就是为了防止专属站对不属于它的番号乱匹配, 所以放行结果必须核对番号: 与检索番号不是同一部的
    当作空结果丢弃. 最终结果只来自兜底站时没有别的来源印证, 一律记成身份待审.
    """
    state.fallback_sites = [node.cache_key for node in nodes]
    current().warning(
        "no usable result, retrying sources skipped by number prefix",
        number=query.number,
        sites=[node.site for node in nodes],
    )
    for node in nodes:
        state.fetched.pop(node.cache_key, None)
    groups = [
        [node for node in nodes if node.site not in deferred],
        [node for node in nodes if node.site in deferred],
    ]
    for index, group in enumerate(groups):
        if not group:
            continue
        partial = copy.deepcopy(state.result) if index else None
        await _fetch_phase(state, group, query, crawlers, snapshots, partial, routed=False)
        _discard_mismatched(state, group, query)
        await _load_identity_names(load_actor_identity, state, group)
        _check_identity(graph, state, group, crawlers)
    for node in nodes:
        current().note_fallback_route(node.cache_key)
    state.fallback_hits = [node.cache_key for node in nodes if state.fetched.get(node.cache_key) is not None]
    _mark_fallback_disputes(state, nodes, query.number)
    rules = await _load_rules(load_rules, graph, state, queried, base=rules)
    await _load_actor_identity(load_actor_identity, graph, state)
    _resolve_scalars(graph, state, rules)
    return rules


def _discard_mismatched(state: ExecutionState, nodes: Sequence[FetchNode], query: SearchQuery) -> None:
    for node in nodes:
        data = state.fetched.get(node.cache_key)
        if data is None or _same_film_number(data.number, query.number):
            continue
        current().warning(
            "fallback result number mismatch",
            site=node.site,
            found=data.number,
            number=query.number,
        )
        state.fetched[node.cache_key] = None
        if node.cache_key not in state.failed:
            state.failed.append(node.cache_key)
        current().record_site_outcome(
            site=node.cache_key,
            outcome=SiteOutcomeKind.FAILED,
            reason=FailureReason.NO_USABLE_METADATA,
            detail="fallback result number mismatch",
        )


def _mark_fallback_disputes(state: ExecutionState, nodes: Sequence[FetchNode], number: str) -> None:
    """兜底站取到了结果: 它是唯一来源, 没有别的站印证 (含前缀表没收这个厂牌), 记成存疑待审, 不走自动整理."""
    keys_by_site: dict[str, list[str]] = {}
    for node in nodes:
        if state.fetched.get(node.cache_key) is not None and node.cache_key not in state.excluded:
            keys_by_site.setdefault(node.site, []).append(node.cache_key)
    for site, keys in keys_by_site.items():
        if site in state.disputed:
            state.disputed[site].dimensions.append(FALLBACK_DIMENSION)
            continue
        state.disputed[site] = SiteExclusion(
            site=site,
            main_sites=[],
            conflicts_with=[],
            dimensions=[FALLBACK_DIMENSION],
            comparisons={},
            # 带 site 的差异行: 身份待审按它判断「这个站上次标出过」, 下次重刮没有存疑时才会自动清掉.
            differences=[{"site": site, "field": FALLBACK_DIMENSION, "nfo": None, "online": number}],
            needs_review=True,
            cache_keys=keys,
        )


def _prefix_routed(crawler: object) -> bool:
    return isinstance(crawler, PrefixRoutedCrawler) and crawler.routes_by_prefix()


async def _load_identity_names(
    load: LoadActorIdentity | None, state: ExecutionState, phase_nodes: Sequence[FetchNode]
) -> None:
    """(fork, A1) 站级身份核对前把这一段各站与用户手改锁定的演员名交给演员库查实体, 演员比对才能认出旧艺名 / 现艺名是同一人.
    只有 2 个以上来源有演员时才查 (同 ``_load_actor_identity``); 已查过的名字不重复查."""
    lists = [data.actors for node in phase_nodes if (data := state.fetched.get(node.cache_key)) and data.actors]
    if state.witness is not None and state.witness.view is not None and state.witness.view.actors:
        # 用户手改锁定的演员 (比对键即归一后的名字), 不是旧 NFO.
        lists.append([FilmActor(name=key) for key in sorted(state.witness.view.actors)])
    if len(lists) < MIN_SOURCES_FOR_ACTOR_LOOKUP:
        return
    await _load_names_identity(load, state, lists)


PREFIX_MAKER_MIN_FILMS = 3


def _judge_unfetched_stale(
    graph: FetchGraph, state: ExecutionState, snapshots: Mapping[SourceKey, dict], stamp: str, *, quiet: bool = False
) -> dict[str, dict]:
    """(fork) 这次没取、只在库里留着的旧快照 (``_stale``, 多是兜底站) 也和定下的主群比一次: 判为另一部片的打排除标记,
    免得另一部同号片的旧快照一直当本片的挂着. 返回 快照键 -> 带标记的原快照."""
    if not state.main_sites:
        return {}
    old: dict[SourceKey, MediaMetadata] = {}
    for key, snapshot in snapshots.items():
        site = key.split(":", 1)[0]
        # 没取到数据的节点 (兜底站跳过等) 在 ``fetched`` 里是 ``None``, 同样要核对
        got = state.fetched.get(key) is not None
        if got or site == SiteName.LOCAL_NFO or not is_stale(snapshot) or IDENTITY_MARK in snapshot:
            continue
        try:
            old[key] = _normalize_source_text(MediaMetadata(**snapshot), site)
        except TypeError, ValueError:
            continue
    if not old:
        return {}
    with actor_entity_scope(state.actor_identity), prefix_maker_scope(_prefix_maker_keys(state)):
        main_views = build_views(
            (node.site, state.usable.get(node.cache_key)) for node in graph.nodes if node.site in state.main_sites
        )
        new_views = build_views((key.split(":", 1)[0], data) for key, data in old.items())
        judged = judge_new_sites(
            new_views,
            main_views,
            state.first_site,
            file_duration=state.witness.file_duration if state.witness else None,
        )  # (fork)
        found = dict(judged.excluded)
        # 只记了存疑 / 搁置 (几份旧快照互相印证时会这样), 但和这部片已经排除掉的那部是同一部的, 一样排除
        doubtful = {**judged.held, **judged.disputed}
        if doubtful:
            wrong = build_views(_excluded_snapshots(state, snapshots))
            for view in new_views:
                if view.site in doubtful and any(compare_views(view, w).relation is Relation.SAME for w in wrong):
                    found[view.site] = dataclasses.replace(doubtful[view.site], needs_review=False)
    out: dict[str, dict] = {}
    for key in old:
        exclusion = found.get(key.split(":", 1)[0])
        if exclusion is None:
            continue
        exclusion.cache_keys.append(key)
        out[key] = {**snapshots[key], IDENTITY_MARK: identity_mark("excluded", stamp, _mark_details(exclusion))}
        if quiet:
            continue
        current().warning(
            "stale snapshot excluded by identity check",
            site=exclusion.site,
            number=state.number,
            dimensions=exclusion.dimensions,
        )
    return out


async def _rejudge_legacy_marks(
    graph: FetchGraph,
    state: ExecutionState,
    query: SearchQuery,
    snapshots: Mapping[SourceKey, dict],
    load_actor_identity: LoadActorIdentity | None,
) -> Mapping[SourceKey, dict]:
    """(fork) 离线重判: 这次没进聚合的旧格式标记快照 (``is_legacy_mark``; 第三段没触发 / 没有要补的字段 / 站不在路由里) 按现行规则各判一次,
    只改标记, 不拿它补字段. 兜底站用第三段的身份核对 (``judge_rescue``), 别的站与定下的主群比 (``judge_new_sites``).

    同一部: 去掉标记; 否则写带 ``reason`` 的新标记, 以后不再算旧格式. 结果记进 ``state.legacy_rejudged``; 返回换上结果后的快照."""
    stamp = datetime.now(UTC).isoformat()
    judged: dict[SourceKey, dict] = {}
    cleared: list[SourceKey] = []
    for key, snapshot in snapshots.items():
        site = key.split(":", 1)[0]
        # 进了这次聚合的 (``fetched`` 有数据) 由站级 / 第三段核对写新标记
        if state.fetched.get(key) is not None or key in state.excluded or not _legacy_rejudgeable(snapshot):
            continue
        bare = {k: v for k, v in snapshot.items() if k != IDENTITY_MARK}
        try:
            data = _normalize_source_text(MediaMetadata(**bare), site)
        except TypeError, ValueError:
            continue
        if _contradicts_hint(site, data, query):
            continue  # 对不上线索的快照不用, 也不改库里的标记
        exclusion: SiteExclusion | None = None
        mark_state = "excluded"
        if site in RESCUE_SOURCE_IDS:
            references = _rescue_references(graph, state)
            await _load_names_identity(load_actor_identity, state, [data.actors, *(_ref_actors(r) for r in references)])
            known_male = known_male_keys(
                state.result.actors,
                *(m.actors for m in _gender_sources(state).values() if m is not None),
                data.actors,
            )
            with actor_entity_scope(state.actor_identity):
                verdict = judge_rescue(
                    site,
                    data,
                    references,
                    known_male,
                    state.witness.file_duration if state.witness is not None else None,
                    _rescue_supporters(graph, state, key),
                )
            if not verdict.accepted:
                exclusion = verdict.to_exclusion()
        else:
            await _load_names_identity(load_actor_identity, state, [data.actors])
            with actor_entity_scope(state.actor_identity), prefix_maker_scope(_prefix_maker_keys(state)):
                main_views = build_views(
                    (node.site, state.usable.get(node.cache_key))
                    for node in graph.nodes
                    if node.site in state.main_sites and node.site != site
                )
                if not main_views:
                    # 没有可比的主群: 照旧排除, 只补上理由
                    judged[key] = {**snapshot, IDENTITY_MARK: {**snapshot[IDENTITY_MARK], "reason": "unspecified"}}
                    continue
                fd = state.witness.file_duration if state.witness else None  # (fork)
                found = judge_new_sites(build_views([(site, data)]), main_views, state.first_site, file_duration=fd)
            if site in found.excluded:
                exclusion = found.excluded[site]
            elif site in found.held:
                mark_state, exclusion = "held", found.held[site]
            elif site in found.disputed:
                mark_state, exclusion = IDENTITY_DISPUTED, found.disputed[site]
        if exclusion is None:
            judged[key] = bare
            cleared.append(key)
        else:
            judged[key] = {**snapshot, IDENTITY_MARK: identity_mark(mark_state, stamp, _mark_details(exclusion))}
    if not judged:
        return snapshots
    # 放行的旧快照下次重算就是没标记的 ``_stale`` 快照, 会过 ``_judge_unfetched_stale``: 这次一并过, 免得两次结果不同
    stale_excluded = _judge_unfetched_stale(graph, state, {**snapshots, **judged}, stamp, quiet=True)
    judged.update({key: stale_excluded[key] for key in cleared if key in stale_excluded})
    state.legacy_rejudged.update(judged)
    state.rejudged_keys.update(judged)
    for key, snapshot in judged.items():
        if IDENTITY_MARK in snapshot:  # 链接与编号在第三段里可能已照记, 判成另一部后不挂
            state.result.source_urls.pop(key, None)
            state.result.external_ids.pop(key, None)
    current().info(
        "legacy identity marks rejudged",
        number=state.number,
        cleared=sorted(key for key, snap in judged.items() if IDENTITY_MARK not in snap),
        marked=sorted(key for key, snap in judged.items() if IDENTITY_MARK in snap),
    )
    return {**snapshots, **judged}


def _excluded_snapshots(
    state: ExecutionState, snapshots: Mapping[SourceKey, dict]
) -> Iterator[tuple[str, MediaMetadata]]:
    """(fork) 已判为另一部片的快照 (这次排除的, 加库里带排除标记的), (站, 数据)."""
    for key, snapshot in snapshots.items():
        mark = snapshot.get(IDENTITY_MARK)
        stored = isinstance(mark, Mapping) and mark.get("state") == "excluded"
        if key not in state.excluded and not stored:
            continue
        try:
            yield key.split(":", 1)[0], _normalize_source_text(MediaMetadata(**snapshot), key.split(":", 1)[0])
        except TypeError, ValueError:
            continue


def _prefix_maker_keys(state: ExecutionState) -> frozenset[str]:
    """(fork) 库里同一番号前缀的别的片 (至少 ``PREFIX_MAKER_MIN_FILMS`` 部) 全都带着的片商 / 厂牌名键; 不一致或不够为空."""
    census = state.series_census
    prefix = number_prefix(state.number)
    if census is None or not prefix:
        return frozenset()
    mine = state.number.upper()
    others = [
        facts.studios | facts.publishers
        for number, facts in census.facts.items()
        if number != mine and number_prefix(number) == prefix
    ]
    return frozenset.intersection(*others) if len(others) >= PREFIX_MAKER_MIN_FILMS else frozenset()


def _check_identity(
    graph: FetchGraph, state: ExecutionState, phase_nodes: Sequence[FetchNode], crawlers: Mapping[str, CrawlerLike]
) -> bool:
    with actor_entity_scope(state.actor_identity), prefix_maker_scope(_prefix_maker_keys(state)):  # (fork)
        return _check_identity_scoped(graph, state, phase_nodes, crawlers)


def _check_identity_scoped(
    graph: FetchGraph, state: ExecutionState, phase_nodes: Sequence[FetchNode], crawlers: Mapping[str, CrawlerLike]
) -> bool:
    """站级身份核对: 把认成另一部片的站排除. 第一段完整核对定出主群, 第二段新站只和既有主群比.

    有用户文件的证据 (``state.witness``) 时它先于站与站之间的核对 (``judge_sites``): 证据胜出的, 对立站排除 (权威站也不例外),
    之后第二段的权威站不再撤销已定的排除; 定不下的, 对立站 held. 第二段新站先与证据比: 判为不同片的按第一段的处置排除 / held.
    """
    views = build_views((node.site, state.fetched.get(node.cache_key)) for node in phase_nodes)
    if not views:
        return False
    keys = [(node.site, node.cache_key) for node in phase_nodes]
    forced: dict[str, SiteExclusion] = {}
    held: dict[str, SiteExclusion] = {}
    witness_disputed: dict[str, SiteExclusion] = {}
    if state.witness is not None:
        all_views = build_views((n.site, state.fetched.get(n.cache_key)) for n in graph.nodes)
        state.released_invalid.update(released_status(all_views, state.witness.released).invalid)
    if state.phase1_done and state.witness is not None and state.witness.file_duration is not None:
        # 第二段 / 兜底放行的新站: 先过文件时长初筛 (与第一段同口径, 参照系是已取到的全部站).
        screen = duration_screen(all_views, state.witness)
        here = {v.site for v in views}
        state.duration.update({site: rel for site, rel in screen.relations.items() if site in here})
        state.demoted.update(exclusions_by_key({s_: e for s_, e in screen.demoted.items() if s_ in here}, keys))
        forced.update({s_: e for s_, e in screen.excluded.items() if s_ in here})
        views = [v for v in views if v.site not in forced]
    if state.judged and state.witness is not None and state.witness_report is not None:
        # 第二段 / 兜底放行的新站: 与用户文件证据判为不同片的, 按第一段的处置办 (胜出 => 排除, 定不下 => held).
        rest: list[SiteView] = []
        decision = state.witness_report.decision
        for view in views:
            if witness_relation(state.witness, view, decision) is not Relation.DIFFERENT:
                rest.append(view)
            else:
                forced[view.site] = exclude_by_witness(view, state.witness, state.main_sites, decision)
        views = rest
    elif state.witness is not None and state.main_sites:
        # 第一段没有对立站 (证据没出过手): 第二段新站里用户本人的判断 / 文件时长足以排除的, 照排.
        opposed = witness_excludes_new_sites(views, state.witness, state.main_sites)
        if state.witness_report is not None and state.witness_report.decision is WitnessDecision.UNMATCHED:
            # (fork, Q591) 第一段已定「手改值与所有来源都对不上」: 新站同样只记存疑
            by_site = {v.site: v for v in views}
            witness_disputed.update({s_: dispute_by_witness(by_site[s_], state.witness) for s_ in opposed})
        else:
            forced.update(opposed)
            views = [v for v in views if v.site not in forced]
    found: dict[str, SiteExclusion] = {}
    disputed: dict[str, SiteExclusion] = {}
    reopened = False
    if views:
        reopened, found, disputed = _judge_phase(graph, state, views, phase_nodes, crawlers)
    found = {**found, **forced}
    disputed = {**witness_disputed, **disputed}
    protect_pinned(
        found, held, disputed, (state.demoted, state.image_barred, state.held)
    )  # (fork) 用户指定的站不处置, 改记存疑
    if forced and state.witness_report is None:
        state.witness_report = WitnessReport(
            WitnessDecision.DURATION,
            WitnessStrength.FILE,
            [],
            sorted(forced),
            "文件时长与已取到的站吻合、与这些站差很远且判为不同片",
        )
    state.excluded.update(exclusions_by_key(found, keys))
    state.disputed.update(disputed)
    state.held.update(exclusions_by_key(held, keys))
    for exclusion in found.values():
        current().warning(
            "source excluded by identity check",
            site=exclusion.site,
            number=state.number,
            dimensions=exclusion.dimensions,
            conflicts_with=exclusion.conflicts_with,
            basis=exclusion.basis or None,
        )
    for exclusion in disputed.values():
        current().warning(
            "source identity disputed, nothing excluded",
            site=exclusion.site,
            number=state.number,
            dimensions=exclusion.dimensions,
            conflicts_with=exclusion.conflicts_with,
        )
    for exclusion in held.values():
        current().warning(
            "source held by file witness",
            site=exclusion.site,
            number=state.number,
            dimensions=exclusion.dimensions,
        )
    return reopened


def _judge_phase(
    graph: FetchGraph,
    state: ExecutionState,
    views: Sequence[SiteView],
    phase_nodes: Sequence[FetchNode],
    crawlers: Mapping[str, CrawlerLike],
) -> tuple[bool, dict[str, SiteExclusion], dict[str, SiteExclusion]]:
    """站与站之间 (加上第一段的用户文件证据) 的核对一段; 返回 (是否撤销了已有排除, 确定排除, 存疑)."""
    if state.identity_frozen:
        return _resolve_deferred(graph, state, views, phase_nodes), {}, {}
    if state.main_sites:
        by_site = {
            v.site: v
            for v in build_views(
                (node.site, state.fetched.get(node.cache_key)) for node in graph.nodes if node.site in state.main_sites
            )
        }
        main_views = [by_site[site] for site in state.main_sites if site in by_site]
        wrong_views = build_views(
            (node.site, state.fetched.get(node.cache_key)) for node in graph.nodes if node.cache_key in state.excluded
        )
        fd = state.witness.file_duration if state.witness is not None else None
        new_sites = judge_new_sites(views, main_views, state.first_site, wrong_views, fd)
        found, disputed = new_sites.excluded, new_sites.disputed
        # 第二段新增的站同第一段的口径: 权威站没有与主群的权威锚互相印证 (含前缀不同、cid 对不上) 的降级并记存疑,
        # 非权威站有硬冲突又没有印证的, 图片 / 剧照 / 预告不进候选表. 这里的存疑不撤销已有排除 (比不出不是「锚错了」的证据).
        # 非权威站与主群没有任何正面一致的 held (不供值); 权威站与锚只差日期 / 片商的是再贩页 (同片不同发行, 版次按再版).
        keys = [(n.site, n.cache_key) for n in phase_nodes]
        demoted_sites = {n.site for n in graph.nodes if n.cache_key in state.demoted}
        found = {  # (fork) 「没有正面一致 + 硬冲突」的排除与 held 同一口径: 降级的站已有处置
            s: e for s, e in found.items() if not (_no_positive_exclusion(e) and s in demoted_sites)
        }
        held = {s: e for s, e in new_sites.held.items() if s not in demoted_sites}  # 降级的站已有处置 (同第一段)
        state.held.update(exclusions_by_key(held, keys))
        state.reissue.update(exclusions_by_key(new_sites.reissue, keys))
        for exclusion in held.values():
            current().warning("source held: no positive identity match", site=exclusion.site, number=state.number)
        unverified = {
            s: e
            for s, e in unverified_authorities(views, main_views).items()
            if s not in found and s not in disputed and s not in new_sites.reissue
        }
        state.demoted.update(exclusions_by_key(unverified, keys))
        for site, exclusion in unverified.items():
            state.disputed.setdefault(site, exclusion)
        state.image_barred.update(
            exclusions_by_key(
                {
                    s: e
                    for s, e in image_barred_sites(
                        views, [m for m in main_views if m.site not in demoted_sites]
                    ).items()
                    if s not in found
                },
                keys,
            )
        )
    else:
        first = protected_first_site(views, lambda site: _prefix_routed(crawlers.get(site)))
        judgement = judge_sites(views, first, None if state.judged else state.witness)
        state.main_sites = judgement.main
        state.identity_frozen = not judgement.settled
        state.first_site = first
        state.deferred = dict(judgement.deferred)
        state.witness_report = judgement.witness
        if judgement.witness is not None and judgement.witness.decision is not WitnessDecision.NONE:
            # (fork, A1) 旧 NFO 不进证据: 只有用户手改的字段 / 文件片长会排除站.
            current().info(
                "identity file evidence applied",
                number=state.number,
                decision=str(judgement.witness.decision),
                supporting=judgement.witness.supporting,
                opposing=judgement.witness.opposing,
                legacy_nfo_used=False,
            )
        state.phase1_done = True
        state.duration.update(judgement.duration)
        state.demoted.update(exclusions_by_key(judgement.demoted, [(n.site, n.cache_key) for n in phase_nodes]))
        state.judged = state.witness_decided
        state.held.update(exclusions_by_key(judgement.held, [(n.site, n.cache_key) for n in phase_nodes]))
        state.reissue.update(exclusions_by_key(judgement.reissue, [(n.site, n.cache_key) for n in phase_nodes]))
        state.image_barred.update(
            exclusions_by_key(judgement.image_barred, [(n.site, n.cache_key) for n in phase_nodes])
        )
        found, disputed = judgement.excluded, judgement.disputed
    # 权威站与第一段锚定的主群冲突: 锚本身可能就是错的, 之前确定的排除不再可信, 一并转为存疑.
    # 用户文件的证据已经胜出时例外: 排除是证据定的, 不是锚定的, 第二段的权威站不撤销它.
    overridden = state.witness_report is not None and state.witness_report.decision in OVERRIDE_DECISIONS
    anchored = any(not _no_positive_exclusion(e) for e in state.excluded.values())  # (fork)
    reopened = anchored and any(site in AUTHORITATIVE_SITES for site in disputed) and not overridden
    if reopened:
        _reopen_exclusions(state)
        unmatched = {s: _as_held(e) for s, e in found.items() if _no_positive_exclusion(e)}  # (fork)
        state.held.update(exclusions_by_key(unmatched, [(n.site, n.cache_key) for n in phase_nodes]))
        found = {}
    return reopened, found, disputed


def _no_positive_exclusion(exclusion: SiteExclusion) -> bool:
    """(fork) 按「与主群没有正面一致 + 硬冲突」排除的: 依据不是锚, 锚被质疑时退回 held."""
    return exclusion.basis == NO_POSITIVE_CONFLICT_BASIS


def _as_held(exclusion: SiteExclusion) -> SiteExclusion:
    exclusion.basis = NO_POSITIVE_DIMENSION
    exclusion.needs_review = True
    return exclusion


def _reopen_exclusions(state: ExecutionState) -> None:
    """撤销已确定的排除: 全部转为存疑 (取值与 raw 照旧, 记身份待审), 推迟的也不再裁定, 冻结后续核对."""
    for key, exclusion in state.excluded.items():
        if _no_positive_exclusion(exclusion):  # (fork) 不供值的退回 held, 不转成供值的存疑
            state.held[key] = _as_held(exclusion)
            continue
        exclusion.needs_review = True
        state.disputed[exclusion.site] = exclusion
    state.excluded.clear()
    state.deferred = {}
    state.identity_frozen = True
    state.anchor_doubted = True


def _resolve_deferred(
    graph: FetchGraph, state: ExecutionState, views: Sequence[SiteView], phase_nodes: Sequence[FetchNode]
) -> bool:
    """第一段冻结时, 第二段的权威站仍与锚比对: 判同一片 => 推迟的那群聚合站改为确定排除 (返回 True, 调用方重取标量);
    判不同片 => 维持存疑, 并把该权威站记成与锚的争议; 第一段已确定的排除一并撤销为存疑 (有撤销时同样返回 True)."""
    if not state.deferred or not state.main_sites:
        return False
    new_auth = [v for v in views if v.site in AUTHORITATIVE_SITES and v.site not in state.main_sites]
    if not new_auth:
        return False
    by_site = {
        v.site: v
        for v in build_views(
            (node.site, state.fetched.get(node.cache_key)) for node in graph.nodes if node.site in state.main_sites
        )
    }
    anchors = [by_site[s] for s in state.main_sites if s in by_site and s in AUTHORITATIVE_SITES]
    relations = [compare_views(a, v).relation for a in anchors for v in new_auth]
    # 与锚同站点组的新权威站 (r18dev 对 dmm) 是同一份数据, 判同一片不算独立印证.
    independent = [
        compare_views(a, v).relation for a in anchors for v in new_auth if site_group(a.site) != site_group(v.site)
    ]
    if Relation.DIFFERENT in relations:
        disputed = judge_new_sites(new_auth, list(by_site.values()), state.first_site).disputed
        state.disputed.update(disputed)
        for exclusion in disputed.values():
            current().warning(
                "source identity disputed, nothing excluded",
                site=exclusion.site,
                number=state.number,
                dimensions=exclusion.dimensions,
                conflicts_with=exclusion.conflicts_with,
            )
        # 锚与第二段权威站冲突: 锚本身不可信, 第一段已确定的排除 (扎堆之外的站) 同样转为存疑, 调用方重取标量.
        reopened = any(not _no_positive_exclusion(e) for e in state.excluded.values())  # (fork)
        _reopen_exclusions(state)
        return reopened
    if Relation.SAME not in independent:
        return False
    nodes = [(node.site, node.cache_key) for node in graph.nodes]
    state.excluded.update(exclusions_by_key(state.deferred, nodes))
    for site, exclusion in state.deferred.items():
        state.disputed.pop(site, None)
        current().warning(
            "source excluded by identity check",
            site=site,
            number=state.number,
            dimensions=exclusion.dimensions,
            conflicts_with=exclusion.conflicts_with,
        )
    state.deferred = {}
    return True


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
        crawler = crawlers.get(node.site)
        if not isinstance(crawler, RoutedCrawler) or node.cache_key in snapshots or crawler.accepts(routed_query):
            kept.append(node)
            continue
        state.fetched[node.cache_key] = None
        if _prefix_routed(crawler):
            state.skipped_by_prefix.append(node)
        state.routed_out.append(node.site)
    return kept


async def _fetch_phase(
    state: ExecutionState,
    nodes: Sequence[FetchNode],
    query: SearchQuery,
    crawlers: Mapping[str, CrawlerLike],
    snapshots: Mapping[SourceKey, dict],
    partial_result: AggregatedMetadata | None,
    *,
    routed: bool = True,
) -> None:
    if routed:
        nodes = _drop_unrouted(state, nodes, query, crawlers, snapshots, partial_result)
    if not nodes:
        return
    results = await asyncio.gather(
        *(
            _fetch_one(
                node,
                query,
                crawlers,
                snapshots,
                partial_result,
                clue_mismatch=state.clue_mismatch,
                undecided=state.undecided,
                stale_fallback=state.stale_fallback,
                frozen=state.frozen_sites,
                rejudged=state.rejudged_keys,  # (fork)
                circuit=state.circuit_skipped,
                skip_reasons=state.skip_reasons,
                on_demand=state.on_demand_sites,
                observations=state.observations,
                attempts=state.attempts,
            )
            for node in nodes
        )
    )
    for node, data in results:
        cache_key = node.cache_key
        state.fetched[cache_key] = data
        if node.site in state.on_demand_sites:
            continue  # 按需站前两段没发请求 (旧快照已进 fetched 供取值); 要不要请求由第三段定, 请求了才记 queried / failed
        if data is None and node.site in state.frozen_sites:
            if cache_key in state.circuit_skipped:
                state.sites_queried.append(cache_key)  # 熔断跳过也列进任务摘要, 只是不算失败
            continue  # 这个站这次没发请求 (只补抓别的站 / 登录熔断): 既没查过也没失败 (同「爬虫不在映射里」)
        state.sites_queried.append(cache_key)
        if data is None:
            state.failed.append(cache_key)


# 只有这么多个来源有演员时才去演员库查同一人 (单来源没有可比对的).
MIN_SOURCES_FOR_ACTOR_LOOKUP = 2


async def _load_actor_identity(load: LoadActorIdentity | None, graph: FetchGraph, state: ExecutionState) -> None:
    """把演员链上已取到的名字 (含括号别名拆出的各写法) 交给演员库查实体. 只有 2 个以上来源有演员时才查.

    失败只记日志, 取值退回名字写法比较.
    """
    if load is None:
        return
    sources = [
        data.actors for node in graph.field_chains[MetadataField.ACTORS] if (data := state.usable.get(node.cache_key))
    ]
    if sum(1 for actors in sources if actors) < MIN_SOURCES_FOR_ACTOR_LOOKUP:
        return
    await _load_names_identity(load, state, sources)


async def _load_names_identity(
    load: LoadActorIdentity | None, state: ExecutionState, lists: Iterable[Sequence[FilmActor]]
) -> None:
    """这些名单里还没查过的名字 (含括号别名拆出的各写法) 交给演员库查实体; 失败只记日志."""
    if load is None:
        return
    pieces: set[str] = set()
    for actors in lists:
        for item in actors:
            canonical, aliases = split_actor_aliases(normalize_actor_name(item.name))
            pieces.update(piece for piece in (item.name, canonical, *aliases) if piece)
    pending = pieces - state.actor_identity.keys()
    if not pending:
        return
    try:
        found = await load(pending)
    except Exception as error:
        current().warning("actor identity lookup failed, comparing by name only", error=str(error))
        return
    state.actor_identity.update({name: found.get(name, ActorEntity()) for name in pending})
    # 同名异人按本片证据定出实体时, 加载函数顺带给出定出的实体的展示名 (名单会改写成它): 没查过的才收, 已有的不覆盖
    state.actor_identity.update({name: entity for name, entity in found.items() if name not in state.actor_identity})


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
    pending = _names_to_query(pending_rule_names(graph, state.usable, resolved), queried)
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
                    if field in (MetadataField.STUDIO, MetadataField.PUBLISHER):
                        found.update(part_names(value))  # 复合写法拆开后的各段也要能套上规则
    return {kind: found for kind, found in names.items() if found}


PRODUCT_FIELDS: frozenset[MetadataField] = frozenset(
    {MetadataField.TITLE, MetadataField.RUNTIME, MetadataField.RELEASE, MetadataField.STUDIO, MetadataField.PUBLISHER}
)
"""商品相关的标量字段 ((fork) 含标题: 带版次标记): 同作品、不同商品 (降级) 或不同版次的站不供这些字段, 除非别的站都没有值 (图片 / 预告 / 评分 / 外部 ID / 链接同理, 见
``_demoted_last``). 标题、简介、标签、演员、导演、系列是作品相关的字段, 照取值顺序取."""


def _demoted_last(nodes: Sequence[FetchNode], state: ExecutionState) -> list[FetchNode]:
    """降级的节点排到链尾: 别的站有值就不取它, 都没有值时才用它. 退回的旧快照 (刷新失败) 再排在降级之后, 见 ``_stale_last``."""
    demoted = state.demoted_keys
    ordered = (
        [n for n in nodes if n.cache_key not in demoted] + [n for n in nodes if n.cache_key in demoted]
        if demoted
        else list(nodes)
    )
    return _stale_last(ordered, state)


def _actors_from_stale(state: ExecutionState) -> bool:
    """演员名单只来自刷新失败后退回的旧快照 (``stale_fallback``), 且这个站是这次点名要刷新 (``fresh_sites``) 的: 当作「这个字段没有新值」,
    第三段兜底照常触发. 失败冷却期过后再请求失败退回的旧快照不在此列 (那是平常的重试, 不是点名重刷)."""
    source = state.result.field_sources.get(MetadataField.ACTORS)
    return (
        bool(state.stale_fallback)
        and source in state.stale_fallback
        and str(source).split(":", 1)[0] in _FRESH_SITES.get()
        and bool(state.result.actors)
    )


def _stale_last(nodes: Sequence[FetchNode], state: ExecutionState) -> list[FetchNode]:
    """刷新失败后退回的旧快照 (``stale_fallback``) 排到链尾: 同字段这次新取到的站有值就不取它, 都没有值时才用它 (保持相对顺序)."""
    stale = state.stale_fallback
    if not stale:
        return list(nodes)
    return [n for n in nodes if n.cache_key not in stale] + [n for n in nodes if n.cache_key in stale]


#: 几个与文件吻合的片长里, 离文件最近的那个领先这么多分钟以上才越过取值顺序在前的 (差在这以内的不改顺序).
RUNTIME_CLOSER_MARGIN_MINUTES = 1.0


def _runtime_chain(nodes: Sequence[FetchNode], state: ExecutionState) -> list[FetchNode]:
    """片长按取值顺序取**第一个与文件吻合**的值 (A5): 吻合的站在前, 其余照原顺序 (降级的最后); 文件时长未知时就是原顺序.

    (fork, 12c) 吻合的站里片长不止一种 (配信 127 分与 DVD 130 分, 文件 126.6 分都在容差内) 时, 取与文件对上的那个商品的片长:
    离文件最近、且比取值顺序在前的近 ``RUNTIME_CLOSER_MARGIN_MINUTES`` 分钟以上的那个站排到最前, 其余顺序不变."""
    ordered = _demoted_last(nodes, state)
    if not state.duration:
        return ordered
    matched = [n for n in ordered if state.duration.get(n.site) is DurationRelation.MATCH]
    rest = [n for n in ordered if n not in matched]
    fd = state.witness.file_duration if state.witness is not None else None
    if fd is not None and len(matched) > 1:
        gaps: dict[str, float] = {}
        for node in matched:
            data = state.usable.get(node.cache_key)
            if data is not None and data.runtime:
                gaps[node.cache_key] = abs(data.runtime * 60 - fd.seconds) / 60
        if len(gaps) > 1:
            first = next((n for n in matched if n.cache_key in gaps), None)
            best = min(matched, key=lambda n: gaps.get(n.cache_key, float("inf")))
            if first is not None and gaps[first.cache_key] - gaps[best.cache_key] > RUNTIME_CLOSER_MARGIN_MINUTES:
                current().info(
                    "runtime taken from the product closest to the file",
                    site=best.site,
                    gap_minutes=round(gaps[best.cache_key], 1),
                    over=first.site,
                )
                matched = [best, *(n for n in matched if n is not best)]
    return matched + rest


_DMM_PRODUCT_SITES: frozenset[str] = frozenset({"dmm", "wayback_dmm", "r18dev"})
MGS_VERSION_FIELDS: frozenset[MetadataField] = frozenset({MetadataField.TITLE, MetadataField.DIRECTORS})
"""(fork) 文件是 MGSTAGE 版本时, 先看 MGSTAGE 与片商官网的字段 (``_mgs_version_chain``); 发售日另见 ``_prefer_store_release``."""


def _file_is_mgs_version(state: ExecutionState) -> bool:
    """(fork) 用户文件是 MGSTAGE 版本: 实测总时长与某个 MGSTAGE 商品页贴合, 而与 DMM 一系 (``dmm`` / ``wayback_dmm`` / ``r18dev``)
    的任何同版次商品都不贴合 (与影片版本识别 ``release_version.detect`` 的默认登记表同口径: 两边片长都对得上时认 DMM).
    文件时长未知时不认."""
    seconds = state.edition_facts.seconds
    if not seconds:
        return False
    minutes = seconds / 60
    demoted = state.demoted_keys
    fits = {
        key.split(":", 1)[0]
        for key, data in state.usable.items()
        if data is not None
        and key not in demoted
        and data.runtime
        and abs(data.runtime - minutes) <= tight_window(data.runtime)
    }
    return bool(fits & MGS_RUNTIME_SITES) and not fits & _DMM_PRODUCT_SITES


def _mgs_version_chain(nodes: Sequence[FetchNode], state: ExecutionState) -> list[FetchNode]:
    """(fork) MGSTAGE 版本的片名与导演: MGSTAGE, 再片商官网 (及其网页存档), 其余照原顺序.

    官网页写的常是普通版商品 (版次上降级), 仍然提前: 导演是作品的资料, 片名里别的版次标记照常去掉 (``_strip_foreign_edition``).
    被判为别的商品的 MGSTAGE 页不提前. 刷新失败退回的旧快照 (``stale_fallback``) 仍排在这次新取到的站后面."""
    demoted = state.demoted_keys
    stale = state.stale_fallback

    def rank(node: FetchNode) -> int:
        if node.site in MGS_RUNTIME_SITES:
            return 3 if node.cache_key in demoted else 0
        if node.site in STUDIO_OFFICIAL_SITES:
            return 1
        return 2 if node.site in OFFICIAL_ARCHIVE_SITES else 3

    return sorted(nodes, key=lambda n: (n.cache_key in stale, rank(n)))  # 稳定排序: 同档保持原顺序


def _identity_unsettled_sites(state: ExecutionState) -> set[str]:
    """身份没定下的站 (名), 系列闸里不享受官方优先: 存疑的站; 没有主群、或锚被质疑 (撤销了排除 / 第一段推迟了扎堆站的排除) 时所有站;
    身份冻结但主群已确认 (只是某个权威站降级) 时, 只有主群以外的站."""
    sites = {key.split(":", 1)[0] for key in state.fetched}
    if state.anchor_doubted or state.deferred or (state.identity_frozen and not state.main_sites):
        return sites
    out = set(state.disputed)
    if state.identity_frozen:
        out |= sites - set(state.main_sites)
    return out


def _series_gate_for(
    chain: Sequence[FetchNode],
    fetched: Mapping[SourceKey, MediaMetadata | None],
    *,
    number: str = "",
    census: SeriesCensus | None = None,
    untrusted_sites: Collection[str] = (),
    rules: RulesByKind | None = None,
) -> SeriesGate:
    """(fork) 系列字段链上各来源的取舍 (``aggregate/series_gate.py``): 只认官方来源的系列名, 官方没给的别的来源不冲突可补, 明显不是系列名的不取."""
    values = {
        node.cache_key: value
        for node in chain
        if (data := fetched.get(node.cache_key)) is not None
        and (value := getattr(data, "series", None))
        and not (is_remaster_series(value) or is_edition_label_series(value))  # 版次标记另有处理, 不进闸
    }
    # 比对整句片名 / 类型标签的片名与标签只取网上来源的: 旧 NFO 的片名与标签不是可信来源, 不当否决的依据
    web = [data for key, data in fetched.items() if data is not None and key.split(":", 1)[0] != SiteName.LOCAL_NFO]
    titles = [data.title for data in web if data.title]
    tags = [tag for data in web for tag in data.tags]
    keys = [node.cache_key for node in chain if node.site != SiteName.LOCAL_NFO]
    distrust = [k for k in keys if k.split(":", 1)[0] in untrusted_sites]
    settled = [
        data
        for key, data in fetched.items()
        if data is not None and (site := key.split(":", 1)[0]) != SiteName.LOCAL_NFO and site not in untrusted_sites
    ]
    if census is not None:  # (清单 A-21) 这次刚抓到的系列页作品还不在库内统计里
        census = census.with_works(
            [(data.series, data.series_works) for data in web if data.series and data.series_works]
        )
    gate = build_series_gate(
        series_candidates(keys, values),
        titles=titles,
        tags=tags,
        census=census,
        number=number,
        untrusted=distrust,
        facts=dataclasses.replace(_film_facts(number, web, rules), products=_film_products(settled)),
    )
    if gate.note:
        current().info(
            "series decided among unofficial sources",
            outcome=gate.note,
            sources=sorted(k for k in values if k in gate.allowed or k in gate.rejected),
        )
    return gate


def _film_products(settled: Sequence[MediaMetadata]) -> frozenset[ProductKey]:
    """(fork) 身份已定的网上来源带的 DMM 商品编号: DMM 详情页地址与 DMM 图床上的封面、剧照地址. 旧 NFO 的不算."""
    cids = [
        cid
        for data in settled
        for cid in (
            url_cid(data.source_url) if data.source_url and "dmm.co.jp" in data.source_url else None,
            *(image_cid(url) for url in (*data.thumb_urls, *data.poster_urls, *data.extrafanart)),
        )
        if cid is not None
    ]
    return frozenset(parts.product for cid in dict.fromkeys(cids) if (parts := parse_cid(cid)) is not None)


def _film_facts(number: str, web: Sequence[MediaMetadata], rules: RulesByKind | None = None) -> FilmFacts:
    """(fork, 12-21 补认第一部) 本片拿来比相似点的资料: 网上各来源快照给的片商 / 厂牌 / 导演 (先按分类治理规则收敛, 与库里别的片落库后的写法对得上; 再取比对键)
    与最早的发行日. 旧 NFO 的不算."""
    shaped = rules or {}
    studios = frozenset(
        k for data in web for k in name_keys(resolve_field_value(MetadataField.STUDIO, data, shaped).value)
    )
    publishers = frozenset(
        k for data in web for k in name_keys(resolve_field_value(MetadataField.PUBLISHER, data, shaped).value)
    )
    directors = frozenset(
        k
        for data in web
        for d in (resolve_field_value(MetadataField.DIRECTORS, data, shaped).names or [])
        for k in name_keys(d)
    )
    days = [day for data in web if (day := parse_day(data.release)) is not None]
    return FilmFacts(number, studios, publishers, directors, min(days, default=None))


GATE_REJECTED_NOTE = "gate_rejected"
"""``field_notes`` 的前缀 ``gate_rejected:<来源键>:<理由>``: 登记过的规则闸门 (系列闸) 明确拒绝了这个来源给的值."""
CENSUS_UNAVAILABLE_NOTE = "census_unavailable"
"""(fork) 同上的写法, 但库内系列统计读取失败 (``SeriesCensus.unavailable``): 不是规则明确拒绝, 离线重算不能据此自动清空."""


def _reopen_rejected_series(
    chain: Sequence[FetchNode], state: ExecutionState, fetched: Mapping[SourceKey, MediaMetadata | None]
) -> None:
    """(fork) 已取的系列被后到的来源推翻时清掉, 本轮按现有候选重取.

    片商官网等第二段的站到得晚: 第一段链首 (DMM) 的截断写法先过了闸、字段就定了, 官网的完整写法到了也不再回头.
    每轮取值前按当前已取到的快照重算一次闸, 取值站已被拒就让位.
    """
    holder = state.result.field_sources.get(MetadataField.SERIES)
    if holder is None:
        return
    gate = _series_gate_for(chain, fetched)
    if holder not in gate.rejected:
        return
    current().info("series reopened", number=state.number, source=holder, reason=gate.rejected[holder])
    state.result.series = None
    del state.result.field_sources[MetadataField.SERIES]


def _first_phase_title(graph: FetchGraph, state: ExecutionState, first: set[SourceKey]) -> str | None:
    """(fork) 沿标题链找第一段节点里第一个可用的非空片名 (不含旧 NFO; 与标题取值同一口径, 乱码、目标是日文时的中文写法不要)."""
    usable = state.usable
    for node in graph.field_chains.get(MetadataField.TITLE, []):
        if node.cache_key not in first or node.site == SiteName.LOCAL_NFO:
            continue
        if (
            (data := usable.get(node.cache_key)) is not None
            and data.title
            and acceptable_text(MetadataField.TITLE, data.title, graph.field_language, strict=True)
        ):
            return data.title
    return None


def _resolve_scalars(graph: FetchGraph, state: ExecutionState, rules: RulesByKind | None = None) -> None:
    """沿字段链取第一个非空值. 链上仍有未处理节点时中断该字段, 不取后面已返回的站.

    分类字段先按治理规则收敛再判空: 被剔除的取值不算命中, 继续下一个站;
    多值字段整份剔除后为空时同样回退, 部分保留照常采用.
    """
    all_rules = rules or {}
    _refresh_editions(state)
    fetched = state.usable
    # 名字级自动规则 (同步片商 / 厂牌名写的) 套用前核对牌子: r18dev 这次读到的行说这部片属于别的牌子时不套用 (保留原名).
    r18_ids = r18_ids_from_snapshots(
        {key: data.model_dump() for key, data in fetched.items() if data is not None and key.startswith("r18dev")}
    )
    checked_rules, _dropped = drop_foreign_brand_rules(all_rules, r18_ids)
    makers = normalize_makers(fetched, state.maker_lexicon)  # (fork) 片商 / 发行商的「品牌/上级」复合写法按口径拆开
    web_found = any(data is not None and key.split(":", 1)[0] != SiteName.LOCAL_NFO for key, data in fetched.items())
    for field in SCALAR_FIELDS:
        if field == MetadataField.SERIES:
            _reopen_rejected_series(_stale_last(graph.field_chains[field], state), state, fetched)  # (fork)
        if field in state.result.field_sources:
            if field == MetadataField.ACTORS:
                _resolve_actors(graph, state)
            continue
        # 严格判据拒掉的候选里排第一的; 链走完仍无合格候选时用它兜底, 不让字段落空.
        fallback: tuple[str, MediaMetadata] | None = None
        romanized: tuple[str, ResolvedField] | None = None
        interrupted = False
        chain = graph.field_chains[field]
        if field == MetadataField.RUNTIME:
            chain = _runtime_chain(chain, state)
        elif field in PRODUCT_FIELDS:
            chain = _demoted_last(chain, state)
        else:
            chain = _stale_last(chain, state)
        if field in MGS_VERSION_FIELDS and _file_is_mgs_version(state):  # (fork)
            chain = _mgs_version_chain(chain, state)
        series_gate = (
            _series_gate_for(
                chain,
                fetched,
                number=state.number,
                census=state.series_census,
                untrusted_sites=_identity_unsettled_sites(state),
                rules=all_rules,
            )
            if field == MetadataField.SERIES
            else None
        )
        if series_gate is not None:
            state.series_pending = dict(series_gate.pending)
        for node in chain:
            cache_key = node.cache_key
            if cache_key not in fetched:
                interrupted = True
                break
            data = fetched[cache_key]
            if data is None:
                continue
            if field in NFO_NEVER_FIELDS and node.site == SiteName.LOCAL_NFO:
                continue  # (fork) 系列不取旧 NFO: 网上没有就留空
            if web_found and field in NFO_ONLINE_EMPTY_FIELDS and node.site == SiteName.LOCAL_NFO:
                continue  # (fork) 网上有这部片时任何字段都不取旧 NFO: 页面上空着就是没有 (旧 NFO 不是可信来源)
            if series_gate is not None and cache_key in series_gate.rejected:
                current().info(
                    "series candidate rejected",
                    number=state.number,
                    source=cache_key,
                    value=data.series,
                    reason=series_gate.rejected[cache_key],
                )
                if (
                    data.series
                ):  # (fork) 12-21: 闸门明确拒绝的写进字段笔记, 离线重算据此区分「闸门拒绝变空」与「来源没了」
                    notes = state.field_notes.setdefault(str(field), [])
                    census = state.series_census
                    prefix = (
                        CENSUS_UNAVAILABLE_NOTE if census is not None and census.unavailable else GATE_REJECTED_NOTE
                    )
                    note = f"{prefix}:{cache_key}:{series_gate.rejected[cache_key]}"
                    if note not in notes:
                        notes.append(note)
                continue
            if field not in FACET_RULE_FIELDS:
                value = getattr(data, field, None)
                if field == MetadataField.PLOT:
                    value = strip_promo_boilerplate(value)  # (fork) 只有宣传套话的简介不算有值
                if not value:
                    continue
                if acceptable_text(field, value, graph.field_language, strict=True):
                    _fill_scalar(state.result, field, data, cache_key)
                    _strip_foreign_edition(state, field, cache_key)
                    if field == MetadataField.RUNTIME:
                        _note_mgs_runtime(state, cache_key)
                    if field == MetadataField.ACTORS:
                        _resolve_actors(graph, state)
                    break
                if fallback is None and acceptable_text(field, value, graph.field_language, strict=False):
                    fallback = (cache_key, data)
                continue
            if field == MetadataField.PUBLISHER and label_copies_maker(cache_key, data, fetched):  # (fork)
                notes = state.field_notes.setdefault(str(field), [])
                if f"{LABEL_IS_MAKER_NOTE}:{cache_key}" not in notes:
                    notes.append(f"{LABEL_IS_MAKER_NOTE}:{cache_key}")
                continue
            if field == MetadataField.SERIES and is_remaster_series(data.series):
                # (fork) 重制版归入原版的系列: 「AIリマスター（片商）」这类重制版自带的系列名不当系列, 取链上原版给的系列.
                notes = state.field_notes.setdefault(str(field), [])
                if f"edition_label:{cache_key}" not in notes:
                    notes.append(f"edition_label:{cache_key}")
                continue
            if field == MetadataField.TAGS:
                data = _without_lone_compilation(data, cache_key, fetched)  # (fork, Q603)
            if field == MetadataField.TAGS and only_attribute_tags(data.tags, state.number):
                # (fork) 标签全是属性类 / 生成型 (単体作品、サンプル動画...): 收敛后为空, 不算命中, 取下一个站.
                state.field_notes.setdefault(str(field), []).append(f"attribute_only:{cache_key}")
                continue
            # 取值站是 dmm / r18dev 的 (数据冲突交人看) 照常套规则; 别的站的值才按 r18dev 的牌子编号核对.
            applicable = all_rules if cache_key.split(":", 1)[0] in PRIMARY_NAME_SITES else checked_rules
            resolved = resolve_field_value(field, data, applicable)
            maker_notes: list[str] = []
            if field in (MetadataField.STUDIO, MetadataField.PUBLISHER) and resolved.value:
                resolved, maker_notes = split_resolved_maker(  # (fork)
                    field, getattr(data, field, None), resolved, makers, applicable.get(RULE_FIELD_KINDS[field], {})
                )
            if resolved.empty:
                continue
            if field == MetadataField.SERIES and is_edition_label_series(resolved.value):  # (fork)
                # リマスター版的「系列」是版本 / 企划标记 (AIリマスター（片商）), 不当系列; 链上别的来源给了原作系列就取它.
                state.field_notes.setdefault(str(field), []).append(f"edition_label:{cache_key}")
                continue
            if field in JP_PREFERRED_FIELDS and graph.field_language.get(field) == Language.JP and _romanized(resolved):
                # 日文口径的字段: 罗马字候选排到所有含日文的候选之后, 链上没有别的写法时才用它.
                if romanized is None:
                    romanized = (cache_key, resolved)
                continue
            _fill_resolved(state.result, field, resolved, cache_key)
            for note in maker_notes:
                state.field_notes.setdefault(str(field), []).append(
                    f"{note.split(':', 1)[0]}:{cache_key}" if note == "composite_split" else note
                )
            break
        if field not in state.result.field_sources and romanized is not None and not interrupted:
            _fill_resolved(state.result, field, romanized[1], romanized[0])
            state.field_notes.setdefault(str(field), []).append(f"romanized_only:{romanized[0]}")
        # (fork) 简介的罗马字兜底推迟到第三段之后 (``_fill_foreign_only_plot``): 先让兜底站补日文原文.
        if (
            field not in state.result.field_sources
            and fallback is not None
            and not interrupted
            and field != MetadataField.PLOT
        ):
            _fill_scalar(state.result, field, fallback[1], fallback[0])
            _strip_foreign_edition(state, field, fallback[0])
        if field == MetadataField.SERIES:
            _complete_truncated_series(state)


def _same_or_unsettled(
    same: Callable[[str, str], bool],
    unsettled: Sequence[UnsettledName],
    linked: Callable[[str, str], bool] | None = None,
) -> Callable[[str, str], bool]:
    """同一人比较, 另把指认待审的人 (``UnsettledName``) 各站的写法都算作名单里那一位: 官方写法对应的实体还没定,
    不能因为官方名单写了它就补成另一个人、再把名单里那一位并掉.

    例外: 两个写法经演员库连得上 (``linked``, 即 ``actor_merge.library_linked``: 歧义名命中的实体里有官方写法的实体) 时, 官方署名就是
    认人的证据, 这里不算同一位置, 交官方名单核对按「各剩一人且连得上」用官方写法顶替 (SBNS-012: DMM「白坂百合」顶替「白坂ゆり」)."""
    spellings = [frozenset({item.name, *item.written.values()}) for item in unsettled]

    def check(a: str, b: str) -> bool:
        if same(a, b):
            return True
        if linked is not None and linked(a, b):
            return False
        return any(a in names and b in names for names in spellings)

    return check


def _complete_truncated_series(state: ExecutionState) -> None:
    """(fork) 取到的系列是站点截短的写法 (以省略号结尾), 本片来源里又没有完整写法时, 按库里同一厂牌番号的片换成完整写法
    (``SeriesCensus.full_writing``: 别的片上同一部片的来源同时写了截断写法和唯一一个以它开头的完整写法). 来源键不变, 记一条笔记."""
    series = state.result.series
    census = state.series_census
    if not series or census is None:
        return
    full = census.full_writing(series, state.number)
    if not full or full == series:
        return
    state.result.series = full
    notes = state.field_notes.setdefault(str(MetadataField.SERIES), [])
    if "truncated_completed" not in notes:
        notes.append("truncated_completed")
    current().info("series truncation completed from library", number=state.number, value=series, full=full)


TITLE_CUT_SITES = frozenset({"javbus", "sougouwiki_film"})
"""(fork) 会在固定字数处截断片名而不带省略号的站."""
TITLE_CUT_LENGTHS = range(99, 101)
_WIKI_TITLE_TAIL = re.compile(r"\s*（[^（）]*）\s*$")
"""(fork) 百科站在片名后接的「（片商／厂牌）」."""


def _stored_titles(state: ExecutionState, snapshots: Mapping[SourceKey, dict]) -> dict[SourceKey, MediaMetadata]:
    """(fork) 这次没取、只在库里留着的快照 (没带身份标记、不是旧快照): 片名开头对得上时同样能补全."""
    out: dict[SourceKey, MediaMetadata] = {}
    for key, snapshot in snapshots.items():
        mark = snapshot.get(IDENTITY_MARK)
        released = isinstance(mark, Mapping) and mark.get("state") == "released"
        if state.fetched.get(key) is not None or is_stale(snapshot) or (mark is not None and not released):
            continue
        try:
            out[key] = _normalize_source_text(MediaMetadata(**snapshot), key.split(":", 1)[0])
        except TypeError, ValueError:
            continue
    return out


def _title_candidates(
    chain: Sequence[FetchNode], state: ExecutionState, snapshots: Mapping[SourceKey, dict]
) -> list[tuple[str, str]]:
    """(fork) 可用来补全片名的 (来源键, 标题): 身份通过、不是降级商品、不是旧 NFO、日文; 片商官网在前, mgstage 次之, 其余照字段链."""
    fetched = {**_stored_titles(state, snapshots), **state.usable}
    barred = _disputed_site_names(state)
    demoted = set(state.demoted)
    out: list[tuple[int, str, str]] = []
    in_chain = [node.cache_key for node in chain]
    for key in [*in_chain, *(k for k in fetched if k not in in_chain)]:  # 字段链之外的 (兜底站) 排在后面
        data = fetched.get(key)
        site = key.split(":", 1)[0]
        if data is None or not data.title or site == SiteName.LOCAL_NFO:
            continue
        if site in barred or key in demoted:
            continue
        title = strip_number_prefix(strip_title_noise(data.title, _TITLE_NOISE.get()), data.number)
        if title and site.startswith("sougouwiki"):
            title = _WIKI_TITLE_TAIL.sub("", title)
        title = strip_edition_markers(title)
        if not title or not has_kana(title):
            continue
        rank = 0 if site in STUDIO_OFFICIAL_SITES else (1 if site == SiteName.MGSTAGE else 2)
        out.append((rank, key, title))
    return [(key, title) for _, key, title in sorted(out, key=lambda item: item[0])]


def _complete_truncated_title(
    chain: Sequence[FetchNode], state: ExecutionState, snapshots: Mapping[SourceKey, dict]
) -> None:
    """(fork) 取到的片名是站点截短的写法, 别的可用来源给了完整写法时换成完整的 (``title_completion``); 来源记实际取值的站."""
    title = state.result.title
    source = str(state.result.field_sources.get(MetadataField.TITLE) or "").split(":", 1)[0]
    if not title or not has_kana(title):
        return
    cut = source in TITLE_CUT_SITES and len(title) in TITLE_CUT_LENGTHS
    if not (cut or is_truncated(title)):
        return
    names = {
        piece
        for data in state.usable.values()
        if data is not None
        for actor in data.actors
        if actor.name
        for piece in (actor.name, *split_actor_aliases(actor.name)[1])
    }
    candidates = _title_candidates(chain, state, snapshots)
    official = {key for key, _ in candidates if key.split(":", 1)[0] in STUDIO_OFFICIAL_SITES}  # (fork)
    found = complete_title(title, candidates, names, cut=cut, whole=official)
    if found is None:
        return
    key, full = found
    state.result.title = full
    state.result.field_sources[MetadataField.TITLE] = key
    notes = state.field_notes.setdefault(str(MetadataField.TITLE), [])
    if "truncated_completed" not in notes:
        notes.append("truncated_completed")
    current().info("title truncation completed", number=state.number, source=key)


def _apply_reissue_pages(edition: EditionDecision, reissue: Mapping[SourceKey, SiteExclusion]) -> None:
    """身份核对认出的再贩页 (``Judgement.reissue``) 记成再版: 发售日等商品级字段让位 (除非文件本身就是再版), 链接 / 评分 / 演员照用."""
    for key in reissue:
        if key in edition.kinds and edition.kinds[key] is not EditionKind.REISSUE:
            edition.kinds[key] = EditionKind.REISSUE
        if key in edition.kinds and edition.target is not EditionKind.REISSUE:
            edition.demoted.add(key)


def _refresh_editions(state: ExecutionState) -> None:
    """(fork) 按已取到的、身份通过的快照重算版次: 各快照是哪个版次、文件是哪个版次、商品级字段该取哪个版次."""
    snapshots = {key: data for key, data in state.usable.items() if data is not None}
    if not snapshots:
        state.edition = None
        return
    # (fork) 旧 NFO 的片长 / 标题 / 日期不参与版次判定 (清单 A-16): 有网上快照时只拿网上的判, 结果里没有它的键.
    state.edition = decide_edition(snapshots, state.edition_facts)
    _apply_reissue_pages(state.edition, state.reissue)
    facts = state.edition_facts
    if not facts.seconds and not facts.name and len(set(state.edition.kinds.values())) > 1:
        # 同号有几个版次的快照、却没有文件事实可判: 按普通版取, 留一条笔记 (任务摘要 / 日志里能查到这次是「没拿到文件」才按普通版)
        notes = state.field_notes.setdefault("edition", [])
        if "no_file_facts" not in notes:
            notes.append("no_file_facts")
        current().info(
            "edition decided without file facts",
            number=state.number,
            kinds=sorted({k.value for k in state.edition.kinds.values()}),
        )
    if state.edition.undecided:
        notes = state.field_notes.setdefault("edition", [])
        if "undecided" not in notes:
            notes.append("undecided")


FOREIGN_LANGUAGE_ONLY_NOTE = "foreign_language_only"
"""(fork) 简介只有罗马字写法可取时的字段备注 (``foreign_language_only:<快照键>``); 取到后照常进翻译."""


def _fill_foreign_only_plot(graph: FetchGraph, state: ExecutionState) -> None:
    """(fork) 第三段之后简介仍为空: 按字段链、再按允许补简介的兜底站 (通过身份核对的先后) 取第一个罗马字写法.

    只取严格口径拒掉、非严格口径接受的写法 (``acceptable_text``), 即链上与兜底站都只有罗马字写法时才走到这里; 旧 NFO 不是可信来源, 不取.
    """
    field = MetadataField.PLOT
    if field in state.result.field_sources or state.result.plot:
        return
    usable = state.usable
    chained = [(node.cache_key, usable.get(node.cache_key)) for node in graph.field_chains[field]]
    rescued = [(cand.key, cand.data) for cand in state.rescue_candidates if field in cand.allowed]
    for key, data in [*chained, *rescued]:
        plot = strip_promo_boilerplate(data.plot) if data is not None else None
        if data is None or not plot or key.split(":", 1)[0] == SiteName.LOCAL_NFO:
            continue
        if acceptable_text(field, plot, graph.field_language, strict=True) or not acceptable_text(
            field, plot, graph.field_language, strict=False
        ):
            continue
        _fill_scalar(state.result, field, data, key)
        _record_source_ref(state.result, key, data)
        state.field_notes.setdefault(str(field), []).append(f"{FOREIGN_LANGUAGE_ONLY_NOTE}:{key}")
        return


def _strip_foreign_edition(state: ExecutionState, field: MetadataField, key: SourceKey) -> None:
    """(fork) 标题取自版次与文件不同的快照 (别的版次都没有标题时的兜底): 去掉那个版次的标记."""
    if field is not MetadataField.TITLE or state.edition is None:
        return
    # 版次与文件不同的快照, 或蓝光 / 租赁快照 (没有普通版可换时也不带格式标记): 去掉标题里的版次标记.
    # (fork) 影片库站的标题带蓝光 / 租赁标记只是它的写法 (快照不算那个版次), 文件不是那种格式时照样去掉.
    stray = state.edition.target not in FORMAT_KINDS and marker_kind(state.result.title) in FORMAT_KINDS
    if not stray and key not in state.edition.demoted and state.edition.kinds.get(key) not in FORMAT_KINDS:
        return
    state.result.title = strip_edition_markers(state.result.title) or state.result.title


JP_PREFERRED_FIELDS: frozenset[MetadataField] = frozenset({MetadataField.DIRECTORS, MetadataField.SERIES})
"""日文口径 (``field_language`` 为 jp) 时, 罗马字写法排在含日文写法之后的字段. 演员走名单合并, 不在此列;
片商 / 发行商按「中文 > 英文 > 日文」取, 显示名由片商映射统一, 不在此列."""


def _romanized(resolved: ResolvedField) -> bool:
    values = list(resolved.names) if resolved.names is not None else [resolved.value]
    texts = [v for v in values if isinstance(v, str) and v.strip()]
    return bool(texts) and all(is_romanized(t) for t in texts)


FEMALE_UNKNOWN_NOTE = "female_unknown"
"""``field_notes['actors']``: 去掉男演员后名单为空 (女演员不详): 保留空名单, 不留男演员, 免得与变性演员的片混在一起."""
ACTORS_UNKNOWN_NOTE = "actors_unknown"
"""``field_notes['actors']``: 网上一个站都没给演员名单 (旧 NFO 不作依据, 名单留空, 用户 2026-12-17 定): 与 ``female_unknown`` (只有男演员) 并列,
完整度的「演员」项据此标出「演员不详」, 能筛选出来."""
MALE_REMOVED_NOTE = "male_removed:"
"""``field_notes['actors']`` 里记「只留女演员」剔除了谁的前缀 (后接用「、」连的名字)."""
MALE_DISPUTED_NOTE = "male_disputed:"
"""``field_notes['actors']``: 一个来源标男、另一个来源列为女演员的人 (名单里保留, 另转待审)."""
MALE_UNCONFIRMED_NOTE = "male_unconfirmed:"
"""``field_notes['actors']``: 只在一个来源标男、别的来源没标性别的人 (从标男的来源去掉, 别处写法保留)."""
TRANS_REVIEW_NOTE = "trans_film_male:"
"""``field_notes['actors']``: 变性题材片里标男、没确认是男优的人 (保留, 转待审)."""
_MALE_NOTES = (MALE_REMOVED_NOTE, MALE_DISPUTED_NOTE, MALE_UNCONFIRMED_NOTE, TRANS_REVIEW_NOTE)


def _male_screen(state: ExecutionState, sources: Sequence[tuple[str, Sequence[FilmActor]]]) -> MaleScreen:
    """男演员筛选 (主合并与兜底补演员共用同一套规则): 受保护标记与变性题材判断取自已取到的全部快照."""
    # (fork) 旧 NFO 的标记 / 标题 / 标签不当判定依据; 网上一份快照都没有时才看它
    snapshots = _web_snapshots(state) or [data for data in state.usable.values() if data is not None]
    return screen_male_actors(
        sources,
        state.actor_identity,
        marked=protected_names_from_marks(
            m for data in snapshots for m in data.placeholder_values.get("actor_marks", [])
        ),
        trans_film=is_trans_film(
            [*(tag for data in snapshots for tag in data.tags), *(d.title or "" for d in snapshots)]
        ),
    )


def _resolve_actors(graph: FetchGraph, state: ExecutionState) -> None:
    """演员名单已定后 (第一段或第二段): 按 ``merge_actor_lists`` 用链上已取到的来源重新合成. 幂等, 可重复调用."""
    field = MetadataField.ACTORS
    chain = graph.field_chains[field]
    if state.result.field_sources.get(field) not in {node.cache_key for node in chain}:
        return
    sources = [
        (node.cache_key, data.actors)
        for node in _stale_last(chain, state)
        if (data := state.usable.get(node.cache_key)) is not None and data.actors
    ]
    # (fork) 旧 NFO 不是判定依据 (清单 A-16): 网上来源给了名单时它不进合并 (不当主选、不当佐证、不挡换名); 只有它给名单时照旧兜底.
    sources = [(k, a) for k, a in sources if k.split(":", 1)[0] not in NON_INDEPENDENT_SITES] or sources
    if not sources:
        return
    # 男演员一律不进片库名单 (用户 12-16 定): 先逐来源去掉男演员, 再在剩下的来源之间比较、挑名单 (只剩男演员的来源等于没有演员).
    # 男演员实体本身不删 (之后成孤儿, 由孤儿清理按规则处理). 去掉的人记进 field_notes.
    screen = _male_screen(state, sources)
    state.male_disputes = list(screen.disputed)
    state.trans_reviews = list(screen.trans_review)
    notes = [
        n for n in state.field_notes.get(str(field), []) if n != FEMALE_UNKNOWN_NOTE and not n.startswith(_MALE_NOTES)
    ]
    if screen.removed:
        notes.append(f"{MALE_REMOVED_NOTE}{'、'.join(screen.removed)}")
    notes.extend(f"{MALE_DISPUTED_NOTE}{d.name}" for d in screen.disputed)
    notes.extend(f"{TRANS_REVIEW_NOTE}{name}" for name in screen.trans_review)
    notes.extend(f"{MALE_UNCONFIRMED_NOTE}{name}" for name in screen.unconfirmed)
    if not screen.sources:
        notes.append(FEMALE_UNKNOWN_NOTE)
        state.field_notes[str(field)] = notes
        state.result.actors = []
        state.result.item_sources["actors"] = {}
        state.primary_actors = []
        state.actor_sources = {}
        state.actor_merge_warnings = []
        state.held_costars = []
        state.unsettled_costars = []
        state.official_held = []
        return
    if all(corroborate_only(key) for key, _ in screen.sources):  # (fork) 清单 A-39: 只有佐证站给了名单
        _withhold_corroborate_only_cast(state, screen.sources, notes)
        return
    # 只有一个来源列出的「多人共用的短名」(官方来源也一样) 不取用, 别的来源有名单就以它们为准; 留一条警告交人工 (用户 12-18「短名单站进待审」)
    usable_sources, held_short = hold_single_site_short_names(
        screen.sources, state.actor_identity, keep=state.approved_costars
    )
    merged = merge_actor_lists(usable_sources, state.actor_identity)
    merged.warnings.extend(f"{SHORT_NAME_HELD_WARNING}:{held.name}" for held in held_short)
    if not merged.actors and corroborate_only(merged.source):  # (fork) 清单 A-39: 别的来源没剩下能用的人
        backing = [(key, actors) for key, actors in screen.sources if corroborate_only(key)]
        _withhold_corroborate_only_cast(state, backing, notes, held_short)
        return
    state.held_costars = [
        *(_held_costar_entry(held) for held in held_short),
        *_backing_only_entries(state, screen.sources),  # (fork)
        *(_replaced_costar_entry(item) for item in merged.replaced),
    ]
    state.unsettled_costars = [_unsettled_costar_entry(item) for item in merged.unsettled]
    if state.official_cast_min_groups > 0:
        linked = library_linked(state.actor_identity)
        # 官方出演者栏 (DMM 等) 对名单: 官方有而名单漏的补上; 名单有而官方没有的, 非官方独立来源组不够就去掉 (官方页没有出演者栏的照旧)
        official = reconcile_official_cast(
            merged.actors,
            usable_sources,
            same=_same_or_unsettled(_Matcher(state.actor_identity).same, merged.unsettled, linked),
            min_groups=state.official_cast_min_groups,
            keep=state.approved_costars,  # 用户采纳过的共演不因官方名单没有而删掉
            linked=linked,  # (fork) 各剩一人且连得上时用官方写法顶替
        )
        if official.applied and (official.added or official.removed or official.renamed):
            merged.actors = official.actors
            for name, key in official.added.items():
                merged.added_by[name] = [key]
            for name in official.removed:
                merged.added_by.pop(name, None)
            if official.renamed:  # 官方写法顶替了待审的歧义名: 人已认定, 撤掉那条指认待审
                state.unsettled_costars = [e for e in state.unsettled_costars if e.get("name") not in official.renamed]
            for old, (new, key) in official.renamed.items():  # (fork)
                merged.added_by.pop(old, None)
                merged.added_by[new] = [key]
                for item in merged.primary_actors:
                    item.name = new if item.name == old else item.name
            merged.warnings.extend(
                [
                    *(f"official_cast_added:{n}" for n in official.added),
                    *(f"official_cast_removed:{n}" for n in official.removed),
                    *(f"official_cast_renamed:{old}->{new}" for old, (new, _) in official.renamed.items()),  # (fork)
                ]
            )
            if official.removed:
                dropped = set(official.removed)
                merged.primary_actors = [a for a in merged.primary_actors if a.name not in dropped]
            # 官方补上的人与名单里已有的另一种写法是同一人 (SBNS-012: 官方「白坂百合」, 别的站「白坂ゆり」是同名异人写法): 只留一个
            _collapse_merged_duplicates(merged, usable_sources, state.actor_identity)
    if state.suppressed_costars:
        # 用户撤回过的补入共演: 主选名单里的人不动, 合并补进来的这些人去掉 (按演员库同一人比对, 不只比名字).
        matcher = _Matcher(state.actor_identity)
        primary = {item.name for item in merged.primary_actors}
        merged.actors = [
            item
            for item in merged.actors
            if item.name in primary or not any(matcher.same(item.name, gone) for gone in state.suppressed_costars)
        ]
        kept = {item.name for item in merged.actors}
        merged.added_by = {name: keys for name, keys in merged.added_by.items() if name in kept}
    _hold_merged_by_official_count(state, merged, usable_sources)  # (fork) 片名人数与官方名单一致: 官方没列的人转待审
    if notes:
        state.field_notes[str(field)] = notes
    else:
        state.field_notes.pop(str(field), None)
    state.result.actors = merged.actors
    state.result.item_sources["actors"] = {
        item.name: (merged.added_by[item.name][0] if merged.added_by.get(item.name) else merged.source)
        for item in merged.actors
    }
    state.result.field_sources[field] = merged.source
    state.primary_actors = [item.name for item in merged.primary_actors]
    state.primary_actor_source = merged.primary_source  # (fork)
    state.actor_sources = merged.added_by
    state.actor_merge_warnings = merged.warnings
    if merged.added_by:
        current().debug("actors merged across sources", source=merged.source, added=merged.added_by)


def _backing_only_entries(
    state: ExecutionState, sources: Sequence[tuple[str, Sequence[FilmActor]]]
) -> list[dict[str, Any]]:
    """(fork) 别的来源的名单全是占位 / 人数 / 匿名写法、只有佐证站写了名字 (清单 A-39): 那些名字记 ``reference_only`` 待审 (用户采纳过的除外)."""
    backing = [(key, actors) for key, actors in sources if corroborate_only(key)]
    others = [actors for key, actors in sources if not corroborate_only(key)]
    if not backing or not all(_nameless_list(actors) for actors in others):
        return []
    matcher = _Matcher(state.actor_identity)
    return [
        costar_entry(_listed_extra(a, backing, matcher.same), CostarStatus.PENDING, CostarReason.REFERENCE_ONLY)
        for a in _dedupe_film_actors([item.model_copy() for _, actors in backing for item in actors])
        if not _nameless_list([a]) and not any(matcher.same(a.name, name) for name in state.approved_costars)
    ]


def _withhold_corroborate_only_cast(
    state: ExecutionState,
    sources: Sequence[tuple[str, Sequence[FilmActor]]],
    notes: list[str],
    held_short: Sequence[HeldName] = (),
) -> None:
    """(fork) 只剩佐证站 (``corroborate_only``, 清单 A-39 的 HMV) 的名单可用: 除用户采纳过的人外都不进名单, 记 ``reference_only`` 待审.
    名单空了时连同演员的字段来源一起撤掉, 让兜底站去补. ``held_short``: 别的来源里被拿掉的单站短名, 照记待审."""
    field = MetadataField.ACTORS
    matcher = _Matcher(state.actor_identity)
    key = sources[0][0]
    listed = _dedupe_film_actors([item.model_copy() for _, actors in sources for item in actors])
    kept = [a for a in listed if any(matcher.same(a.name, name) for name in state.approved_costars)]
    held = [a for a in listed if a not in kept]
    state.result.actors = kept
    state.result.item_sources["actors"] = {a.name: key for a in kept}
    if kept:
        state.result.field_sources[field] = key
    else:
        state.result.field_sources.pop(field, None)
    state.primary_actors = [a.name for a in kept]
    state.primary_actor_source = key if kept else None
    state.actor_sources = {}
    state.actor_merge_warnings = [f"{SHORT_NAME_HELD_WARNING}:{item.name}" for item in held_short]
    state.unsettled_costars = []
    state.official_held = []
    state.held_costars = [
        *(_held_costar_entry(item) for item in held_short),
        *(
            costar_entry(_listed_extra(a, sources, matcher.same), CostarStatus.PENDING, CostarReason.REFERENCE_ONLY)
            for a in held
        ),
    ]
    if notes:
        state.field_notes[str(field)] = notes
    else:
        state.field_notes.pop(str(field), None)


OFFICIAL_COUNT_HELD_WARNING = "official_count_held"
"""(fork) 写进演员合并警告 (``official_count_held:<名字>``): 片名人数与官方名单的人数一致, 主合并定的名单里官方没列的人不写入、转待审
(``cast_count`` 第 1 条, 待审原因 ``official_count_matched``)."""


def _stated_headcount(state: ExecutionState) -> int | None:
    """(fork) 网上来源 (旧 NFO 不算) 的片名里写的出演人数 (``cast_count.stated_cast_size``)."""
    return stated_cast_size(data.title for data in _web_snapshots(state) if data.title)


def _complete_official_lists(
    stated: int | None, sources: Sequence[tuple[str, Sequence[FilmActor]]]
) -> list[Sequence[FilmActor]]:
    """(fork) 非男人数正好等于片名人数的官方名单 (``official_list_is_complete``): 就是完整的出演名单."""
    return [
        actors
        for key, actors in sources
        if key.split(":", 1)[0] in OFFICIAL_ACTOR_SITES and official_list_is_complete(stated, actors)
    ]


def _listed_seats(
    actors: Sequence[FilmActor],
    official: Sequence[Sequence[FilmActor]],
    same: Callable[[str, str], bool],
    approved_names: Collection[str],
) -> list[Seat]:
    """(fork) 名单上的非男演员 (``actors`` 已去男) 在人数核对里的位置: 完整官方名单列没列、用户采纳过没有."""
    return [
        Seat(
            SeatKind.LISTED,
            official=any(same(item.name, other.name) for names in official for other in names),
            approved=any(same(item.name, name) for name in approved_names),
        )
        for item in actors
    ]


def _listed_extra(
    item: FilmActor, sources: Sequence[tuple[str, Sequence[FilmActor]]], same: Callable[[str, str], bool]
) -> ExtraCostar:
    """(fork) 名单上要转待审的人的共演记录素材: 各来源 (旧 NFO 不算) 里他的写法与站点组, 与 ``find_extra_costars`` 同一口径."""
    written = {
        key: next(a.name for a in actors if same(a.name, item.name))
        for key, actors in sources
        if key.split(":", 1)[0] not in NON_INDEPENDENT_SITES and any(same(a.name, item.name) for a in actors)
    }
    return ExtraCostar(
        actor=item.model_copy(), written=written, groups=tuple(dict.fromkeys(site_group(key) for key in written))
    )


def _hold_merged_by_official_count(
    state: ExecutionState, merged: ActorMerge, sources: Sequence[tuple[str, Sequence[FilmActor]]]
) -> None:
    """(fork) 片名有人数、某份官方名单的非男人数正好等于它 (官方名单完整): 主合并定的名单里官方没列的人 (两个站点组补进的也一样) 不写入,
    转待审 ``official_count_matched`` (用户 12-20「总人数对上就按官方的来」). 判定是 ``cast_count.headcount_verdicts``: 用户采纳过的不动;
    拿掉之后少于片名人数 (官方的人在名单里换了写法没认出来) 就不动."""
    state.official_held = []
    stated = _stated_headcount(state)
    official = _complete_official_lists(stated, sources)
    if not official:
        return
    matcher = costar_matcher(state.actor_identity, _costar_lists_of(merged.actors, sources))
    non_male = [item for item in merged.actors if item.gender != ActorGender.MALE]
    verdicts = headcount_verdicts(
        stated,
        _listed_seats(non_male, official, matcher.same, state.approved_costars),
        official_complete=True,
        males=len(merged.actors) - len(non_male),
    )
    gone = [
        item for item, verdict in zip(non_male, verdicts, strict=True) if verdict is SeatVerdict.OFFICIAL_COUNT_MATCHED
    ]
    if not gone:
        return
    names = {item.name for item in gone}
    merged.actors = [item for item in merged.actors if item.name not in names]
    merged.primary_actors = [item for item in merged.primary_actors if item.name not in names]
    merged.added_by = {name: keys for name, keys in merged.added_by.items() if name not in names}
    merged.warnings.extend(f"{OFFICIAL_COUNT_HELD_WARNING}:{item.name}" for item in gone)
    state.held_costars.extend(
        costar_entry(
            _listed_extra(item, sources, matcher.same), CostarStatus.PENDING, CostarReason.OFFICIAL_COUNT_MATCHED
        )
        for item in gone
    )
    state.official_held = [item.name for item in gone]
    current().info(
        "costar held: official cast is complete by the stated headcount",
        number=state.number,
        names=state.official_held,
        stated=stated,
        stage="merge",
    )


def _costar_lists_of(
    actors: Sequence[FilmActor], sources: Sequence[tuple[str, Sequence[FilmActor]]]
) -> list[Sequence[FilmActor]]:
    """(fork) 共演比对用的各份名单: 当前名单与各来源 (旧 NFO 不算)."""
    return [actors, *(a for key, a in sources if key.split(":", 1)[0] not in NON_INDEPENDENT_SITES)]


def acceptable_text(
    field: MetadataField, value: object, field_language: Mapping[MetadataField, Language], *, strict: bool
) -> bool:
    """标题 / 简介候选能否被采用: 含解码替换字符的永不采用; 标题目标语言是日文时, 只可能是中文的写法不当作日文原名;
    简介目标语言是中文 / 日文时, 罗马字 (英文) 写法不算合格 (多语言站缺这种语言时会退回英文).

    ``strict`` 为 False 只拦乱码: 整条链上都没有合格候选时用它兜底, 不让字段为空 (简介的兜底见 ``_fill_foreign_only_plot``).
    """
    if field not in (MetadataField.TITLE, MetadataField.PLOT) or not isinstance(value, str):
        return True
    if is_garbled(value):
        return False
    if strict and field == MetadataField.TITLE and field_language.get(field) == Language.JP:
        return not looks_chinese_not_japanese(value)
    if strict and field == MetadataField.PLOT and field_language.get(field) in CJK_PLOT_LANGUAGES:  # (fork)
        return not is_romanized(value)
    return True


CJK_PLOT_LANGUAGES: frozenset[Language] = frozenset({Language.JP, Language.ZH_CN, Language.ZH_TW})
"""(fork) 简介目标是这些语言时, 罗马字写法排在所有日文 / 中文写法之后: 日文原文翻译出的中文比英文转译的准."""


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


def field_source_key(
    site: str,
    field: MetadataField,
    field_language: FieldLanguage,
    multi_lang_sites: frozenset[SourceName] = MULTI_LANGUAGE_SOURCE_IDS,
) -> SourceKey:
    """字段取值时 ``site`` 对应的快照键 (``raw`` 与 ``field_sources`` 的键): 多语言站带该字段目标语言的后缀."""
    return _cache_key(site, _resolve_lang(site, field, field_language, multi_lang_sites=multi_lang_sites))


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


def _fill_actor_genders(result: AggregatedMetadata, fetched: Mapping[SourceKey, MediaMetadata | None]) -> None:
    """名单已锁定后, 按展示名从各源填空性别 (名字比较忽略全半角与空格). 不改名单与顺序.

    DMM TV 一类来源演员全是未知, 靠这里借其它来源的男 / 女确定; 借不到的保持未知.
    """
    by_name = {gender_key(item.name): item for item in result.actors}
    for data in fetched.values():
        if data is None:
            continue
        for src in data.actors:
            dest = by_name.get(gender_key(src.name))
            if dest is None:
                continue
            if dest.gender == ActorGender.UNKNOWN and src.gender != ActorGender.UNKNOWN:
                dest.gender = src.gender


def _gender_sources(state: ExecutionState) -> dict[SourceKey, MediaMetadata | None]:
    """借性别用的来源结果: 前两段的来源, 加上第三段里**真的补了演员**的兜底来源.

    通过身份核对却没被采用的兜底结果不能决定任何人的性别 (同名不同人的站点把她标成男优, 会永久写进演员).
    (fork) 网上有快照时不借旧 NFO 的性别 (旧 NFO 不是判定依据).
    """
    rescue = _rescue_keys(state)
    adopted = set(state.rescue_field_sources.get(str(MetadataField.ACTORS), ()))
    found = {key: data for key, data in state.usable.items() if key not in rescue or key in adopted}
    web: dict[SourceKey, MediaMetadata | None] = {
        key: data
        for key, data in found.items()
        if data is not None and key.split(":", 1)[0] not in NON_INDEPENDENT_SITES
    }
    return web or found


def _corroborated_directors(usable: Mapping[SourceKey, MediaMetadata | None]) -> frozenset[str]:
    """(fork) 两个以上独立站点组 (``site_group``) 都给出的导演名 (按比对键): 与片商 / 系列同名也是真人 (溜池ゴロー、ヘンリー塚本).
    旧 NFO 不算一组."""
    groups: dict[str, set[str]] = {}
    for key, data in usable.items():
        if data is None or key.split(":", 1)[0] in NON_INDEPENDENT_SITES:
            continue
        for name in data.directors:
            if name and name.strip():
                groups.setdefault(match_key(name), set()).add(site_group(key))
    return frozenset(k for k, g in groups.items() if len(g) >= 2)


def _sanitize_aggregated_lists(meta: AggregatedMetadata, corroborated_directors: Collection[str] = ()) -> None:
    # 同名重复视为噪声 (源站布局镜像 / 爬虫瑕疵), 不入库存.
    meta.actors = _dedupe_film_actors(meta.actors)
    meta.tags = _dedupe_names(meta.tags)
    # 导演里的占位值 (空 / 纯符号 / 不明、名無し 等占位词) 与错填成片商 / 发行商 / 系列的同名值不是人名.
    # 单个字母 (如 X) 是 DMM 登记的真实艺名, 不按字符数过滤.
    # 有 2 个以上独立站点组给出同一个名字时, 不按「与片商 / 系列同名」判占位 (导演本人的社名常与厂牌同名).
    own = (meta.studio, meta.publisher, meta.series)
    kept: list[str] = []
    for director in _dedupe_names(meta.directors):
        same_as = () if match_key(director) in corroborated_directors else own
        if is_placeholder_name(director, same_as=same_as):
            logger.info("director placeholder dropped", number=meta.number, director=director)
        else:
            kept.append(director)
    meta.directors = kept


def _fill_scalar(
    result: AggregatedMetadata,
    field: MetadataField,
    data: MediaMetadata,
    source_key: SourceKey,
) -> None:
    if field == MetadataField.ACTORS:
        result.actors = [item.model_copy() for item in data.actors]
    elif field == MetadataField.TITLE:
        # 标题清洗词表只在取值时用: 第一层快照与 ``raw`` 存的是来源原文, 改词表不会让快照变.
        # 标记可能挡在番号前面: 清完词表再剥一次番号前缀.
        result.title = strip_number_prefix(strip_title_noise(data.title, _TITLE_NOISE.get()), data.number)
    elif field == MetadataField.PLOT:
        # (fork) 宣传套话 (配信声明、画质声明、特集入口等) 同样只在取值时去: 第一层快照存来源原文, 翻译拿到的是去过的.
        result.plot = strip_promo_boilerplate(data.plot)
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


def _without_lone_compilation(
    data: MediaMetadata, cache_key: SourceKey, fetched: Mapping[SourceKey, MediaMetadata | None]
) -> MediaMetadata:
    """(fork, Q603) 只有片商官网标了「総集編」, DMM 一系同一部片的分类里没有, 标题没有合集字样且不到 4 小时: 这个分类不认."""
    if cache_key.split(":", 1)[0] not in STUDIO_OFFICIAL_SITES or not any("総集編" in tag for tag in data.tags):
        return data
    dmm = [
        tag
        for key, other in fetched.items()
        if other is not None and key.split(":", 1)[0] in PRIMARY_NAME_SITES
        for tag in other.tags
    ]
    if not dmm or any("総集" in tag or "ベスト" in tag for tag in dmm):
        return data
    if not data.runtime or data.runtime >= LONG_RUNTIME_MINS or mentions_compilation(data.title or ""):
        return data
    return data.model_copy(update={"tags": [tag for tag in data.tags if "総集編" not in tag]})


def _assemble_url_fields(
    graph: FetchGraph,
    fetched: Mapping[SourceKey, MediaMetadata | None],
    result: AggregatedMetadata,
    cache_keys: Collection[SourceKey] | None = None,
    demoted: Collection[SourceKey] = (),
    barred: Collection[SourceKey] = (),
) -> None:
    """按各字段站点顺序拼接已抓结果的图片地址, 相同地址只保留首次出现. 空值与未返回的站跳过, 不改变相对顺序.

    ``cache_keys`` 限定参与拼接的节点, 段间注入只取第一段节点; 省略时取全部已抓结果.
    """
    collected: dict[str, tuple[list[str], dict[str, str], list[tuple[str, str]]]] = {}
    for field, dst in URL_FIELD_MAP.items():
        urls: list[str] = []
        sources: dict[str, str] = {}
        late: list[tuple[str, str]] = []  # 降级站的地址: 前面没有任何站有值时才兜底
        for node in graph.field_chains[field]:
            if cache_keys is not None and node.cache_key not in cache_keys:
                continue
            if node.cache_key in barred:
                continue  # 硬冲突又没有印证的非权威站: 可能是别的片, 它的图片 / 预告不进候选表
            data = fetched.get(node.cache_key)
            if data is None:
                continue
            value = getattr(data, field, None)
            if not value:
                continue
            items = [value] if isinstance(value, str) else value
            for item in items:
                if not item:
                    continue
                if node.cache_key in demoted:
                    late.append((item, node.cache_key))
                elif item not in sources:
                    urls.append(item)
                    sources[item] = node.cache_key
        if dst == "trailer_urls":  # (fork) 跨站先按清晰度从高到低, 看不出的保持字段链顺序
            urls = clean_first(best_first(urls))  # (fork) javdb 的排最后 (R-29)
            late = sorted(late, key=lambda entry: -(trailer_quality(entry[0]) or 0))
        collected[dst] = (urls, sources, late)
    for dst, (urls, sources, late) in collected.items():
        # 降级 (同作品、不同商品) 的站的封面 / 预告只在别的站都没有时才用; 海报还要看封面: 别的站有封面就留空海报,
        # 物化时从封面裁切, 不拿另一个商品的海报兜底 (没有可用的封面时才轮到降级站的海报).
        covered = dst == "poster_urls" and bool(collected["thumb_urls"][0])
        if not urls and not covered:
            for item, key in late:
                if item not in sources:
                    urls.append(item)
                    sources[item] = key
        if dst == "poster_urls":
            # 海报留给封面裁切时, 降级站的海报记成物化的最后候选 (裁切没成功或关了裁切才用, 用上了才记入 item_sources).
            result.poster_fallback = {}
            if not urls and covered:
                for item, key in late:
                    result.poster_fallback.setdefault(item, key)
        setattr(result, dst, urls)
        result.item_sources[dst] = sources


def _release_date_sources(graph: FetchGraph, state: ExecutionState) -> list[DateSource]:
    """(fork) 日期的来源: RELEASE 链上的站 (降级的最后), 再接上通过身份核对、且允许供日期的兜底站 / 按需站 (不在链上的)."""
    fetched = state.usable
    keys = [node.cache_key for node in _demoted_last(graph.field_chains[MetadataField.RELEASE], state)]
    seen = set(keys)
    for cand in state.rescue_candidates:
        if cand.key not in seen and MetadataField.RELEASE in cand.allowed:
            keys.append(cand.key)
            seen.add(cand.key)
    # 日期是商品级的: 版次与文件不完全相同的商品 (包装版 / 附赠盘版、蓝光、租赁、再版) 内容虽与普通版相同, 发售日 / 配信日却是那件商品自己的
    # (ABP-539: prestige 的「＋未公開映像DVD付き」页配信日比 DMM 普通版早三周). 排到同版次的站后面: 片长、版本标签、配信日来自同一个版本.
    edition = state.edition
    if edition is not None:
        keys.sort(key=lambda k: edition.kinds.get(k, edition.target) is not edition.target)
    # (fork) DMM 存档页也是 DMM 的页面: 这次没取它、库里快照没带身份标记时照样给日期
    stored: dict[SourceKey, MediaMetadata] = {}
    for key, data in _stored_titles(state, state.snapshots).items():
        if key.split(":", 1)[0] == SiteName.WAYBACK_DMM:
            stored[key] = data
            if key not in seen:
                keys.append(key)
    out: list[DateSource] = []
    for key in keys:
        data = fetched.get(key) or stored.get(key)
        if data is None:
            continue
        if (source := date_source_of(key, data)) is not None:
            out.append(source)
    return out


def _resolve_release_dates(graph: FetchGraph, state: ExecutionState) -> None:
    """从所有身份通过的快照里 (含兜底站与按需站) 取实体发售日与配信日, ``release`` 实体优先, 取值规则见 ``aggregate/release_dates``.

    两个日期各自独立取值 (可来自不同站); ``release`` 取 实体日 > 配信日 > 已按链取到的原值,
    ``field_sources["release"]`` 指向实际给出该日期的站. 没有任何站声明日期种类时保持原值与来源.
    再版日不当实体日; 只剩再版日时才拿来当 ``release`` (最后兜底).
    """
    sources = _release_date_sources(graph, state)
    picked = pick_dates(sources)
    physical, digital = picked.physical, picked.digital
    result = state.result
    result.release_physical = physical[0] if physical else None
    result.release_digital = digital[0] if digital else None
    # 两个日期各自的来源 (``field_sources`` 只记 ``release`` 一个): 第二层逐项用.
    result.item_sources["release_physical"] = {physical[0]: physical[1]} if physical else {}
    result.item_sources["release_digital"] = {digital[0]: digital[1]} if digital else {}
    chosen = physical or digital
    if chosen is None and picked.reissue is not None and not result.release:
        chosen = picked.reissue
    if chosen is not None:
        result.release = chosen[0]
        result.field_sources[MetadataField.RELEASE] = chosen[1]
    state.release_review = picked.review
    if picked.dropped:
        current().info("reissue release dates dropped", number=state.number, dropped=picked.dropped)
    _prefer_store_release(state, sources)  # (fork)


_STORE_DATE_SITES: frozenset[str] = frozenset({"dmm", "wayback_dmm"}) | MGS_RUNTIME_SITES


def _prefer_store_release(state: ExecutionState, sources: Sequence[DateSource]) -> None:
    """(fork) MGSTAGE 版本的发售日看 DMM / MGSTAGE: ``release`` 取自别的站、而这两家有日期时改用它们的 (取值规则不变, 只在这两家之间取).
    实体日 / 配信日两项 (``release_physical`` / ``release_digital``) 不动. 按全部来源记下的日期待审不丢 (``_merged_release_review``)."""
    source = str(state.result.field_sources.get(MetadataField.RELEASE) or "").split(":", 1)[0]
    if source in _STORE_DATE_SITES or not _file_is_mgs_version(state):
        return
    picked = pick_dates([s for s in sources if s.key.split(":", 1)[0] in _STORE_DATE_SITES])
    chosen = picked.physical or picked.digital
    if chosen is None:
        return
    state.result.release = chosen[0]
    state.result.field_sources[MetadataField.RELEASE] = chosen[1]
    state.release_review = _merged_release_review(state.release_review, picked.review, chosen, sources)


def _merged_release_review(
    earlier: ReleaseReview | None,
    store: ReleaseReview | None,
    chosen: tuple[str, str],
    sources: Sequence[DateSource],
) -> ReleaseReview | None:
    """(fork) 发售日改用 DMM / MGSTAGE 的 ``chosen`` 后的待审: 原来按全部来源记下的 (``earlier``) 与只看这两家的 (``store``) 合起来,
    留下和改用后的日期有分歧的来源 (含原来选中的那个; 口径同 ``release_dates.disagrees``)."""
    if earlier is None:
        return None if store is None else dataclasses.replace(store, store_preferred=True)
    value, key = chosen
    candidates = {earlier.chosen_key: earlier.chosen} | earlier.others | (store.others if store is not None else {})
    others = {source: other for source, other in candidates.items() if disagrees(sources, (value, key), source, other)}
    return ReleaseReview(value, key, others, store_preferred=True) if others else None


def _release_review_disagreements(state: ExecutionState) -> list[dict[str, Any]]:
    """选定的日期只有一个独立来源、别的来源与它分歧: 记一条待人工审的分歧 (值照取)."""
    review = state.release_review
    if review is None:
        return []
    others = review.others
    first = next(iter(others.values()))
    return [
        {
            "field": str(MetadataField.RELEASE),
            "chosen_site": review.chosen_key.split(":", 1)[0],
            "chosen": review.chosen,
            "majority": {"value": first, "sites": [k.split(":", 1)[0] for k in others], "review": True},
            "values": {review.chosen_key.split(":", 1)[0]: review.chosen}
            | {k.split(":", 1)[0]: v for k, v in others.items()},
            "review": True,
        }
    ]


def _rule_reviews(state: ExecutionState) -> list[dict[str, Any]]:
    """(fork) 规则转人工审的字段, 供刮削落成待审行 (没有旧 NFO 也建): 发售日单一来源与别处分歧; 版次待定."""
    out: list[dict[str, Any]] = []
    review = state.release_review
    if review is not None:
        chosen_site = review.chosen_key.split(":", 1)[0]
        values = {chosen_site: review.chosen} | {k.split(":", 1)[0]: v for k, v in review.others.items()}
        chosen_day = parse_date(review.chosen)
        gaps = []
        for key, value in review.others.items():
            day = parse_date(value)
            if chosen_day is not None and day is not None:
                gaps.append(f"{key.split(':', 1)[0]} {value} (差 {abs((chosen_day - day).days)} 天)")
        out.append(
            {
                "field": str(MetadataField.RELEASE),
                "tag": RULE_REVIEW_RELEASE,
                "value": review.chosen,
                "alternative": next(iter(review.others.values())),
                "evidence": values,
                "reason": (
                    f"{RULE_REASON_PREFIX} {RULE_REVIEW_RELEASE}: 取值来自 {chosen_site} 的 {review.chosen}, "
                    f"{'MGSTAGE 版本改用这一家的日期' if review.store_preferred else '只有它一个独立来源'}, "
                    f"别的来源与它不一致: {'; '.join(gaps)}; 转人工审 (值照取)"
                ),
            }
        )
    candidates = getattr(state, "series_pending", None) or {}
    first = {k: p for k, p in candidates.items() if p.points}
    if candidates and not first and not state.result.series:
        # (fork, 清单 A-21) 单字母系列名: 值不取, 转人工审.
        key, pending = next(iter(candidates.items()))
        site = key.split(":", 1)[0]
        out.append(
            {
                "field": str(MetadataField.SERIES),
                "tag": RULE_REVIEW_SERIES_LETTER,
                "value": pending.value,
                "alternative": "",
                "evidence": {site: pending.value},
                "reason": (
                    f"{RULE_REASON_PREFIX} {RULE_REVIEW_SERIES_LETTER}: {site} 给了系列「{pending.value}」, 只有一个字母, "
                    "多半是页面上别的角标 (没有取值). 选「网上」= 采用, 选「NFO」= 不采用"
                ),
            }
        )
    if first and not state.result.series:
        # (fork, 12-21 补认第一部) 第三方给了系列名、官方给过同名系列, 但本片与官方同名系列只有 1 项相似点: 值不取, 转人工审.
        key, pending = next(iter(first.items()))
        site = key.split(":", 1)[0]
        points = "、".join(pending.points)
        out.append(
            {
                "field": str(MetadataField.SERIES),
                "tag": RULE_REVIEW_SERIES_FIRST,
                "value": pending.value,
                "alternative": "",  # 选「NFO」= 不补认, 系列留空 (空串是候选值: 审核接口不接受缺值的候选)
                "evidence": {site: pending.value, "相似点": f"{points} (对照官方同名系列的 {pending.peer})"},
                "reason": (
                    f"{RULE_REASON_PREFIX} {RULE_REVIEW_SERIES_FIRST}: {site} 给了系列「{pending.value}」, 官方给过同名系列, "
                    f"本片与它的 {pending.peer} 只有 1 项相似点 ({points}), 把握不足, 转人工审 (没有取值). "
                    "选「网上」= 补认进这个系列, 选「NFO」= 不是"
                ),
            }
        )
    male_disputes, trans_reviews = getattr(state, "male_disputes", []), getattr(state, "trans_reviews", [])
    if male_disputes or trans_reviews:
        names = [d.name for d in male_disputes]
        evidence = {
            d.name: f"男: {'、'.join(k.split(':', 1)[0] for k in d.male_in)}; 女: {'、'.join(k.split(':', 1)[0] for k in d.female_in)}"
            for d in male_disputes
        }
        evidence.update(dict.fromkeys(trans_reviews, TRANS_REVIEW_REASON))
        parts = []
        if names:
            parts.append(f"{'、'.join(names)} 在一个来源标男、另一个来源列为女演员, 没有去掉")
        if trans_reviews:
            parts.append(f"{'、'.join(trans_reviews)}: {TRANS_REVIEW_REASON}, 没有去掉")
        disputed = {*names, *trans_reviews}
        listed = [a.name for a in state.result.actors]
        out.append(
            {
                "field": str(MetadataField.ACTORS),
                "tag": RULE_REVIEW_MALE,
                "value": listed,
                # 选「NFO」= 去掉争议者 (名单里剩下的人), 选「网上」= 保留; 不能存争议者本身, 否则选 NFO 会把整份名单换成这几个人.
                "alternative": [n for n in listed if n not in disputed],
                "evidence": evidence,
                "reason": (
                    f"{RULE_REASON_PREFIX} {RULE_REVIEW_MALE}: {'; '.join(parts)} (名单照常保留); 转人工审. "
                    f"选「NFO」= 去掉 {'、'.join(sorted(disputed))}, 选「网上」= 保留"
                ),
            }
        )
    edition = state.edition
    # (fork) 分不出原版与重制版的进待审; 引擎没按文件定版次、文件片长与网上每个来源又都超出版次容差的 (``conflicting_minutes``) 也进待审.
    if edition is not None and edition.undecided and edition.undecided_reason != UNDECIDED_NO_MATCH:
        title_by_key = {
            key: (data.title or "") for key, data in state.usable.items() if data is not None and key in edition.kinds
        }
        remaster = next((k for k, kind in edition.kinds.items() if kind is EditionKind.REMASTER), None)
        evidence = {
            key.split(":", 1)[0] if ":" in key else key: f"{kind.value}: {title_by_key.get(key, '')}".strip()
            for key, kind in edition.kinds.items()
        }
        kinds_text = ", ".join(f"{k}={v.value}" for k, v in edition.kinds.items())
        cause = (
            "文件是普通版还是重制版 (AI リマスター) 判不准 (依据: 文件名 / 片长 / 分辨率都没有定论), "
            "商品级字段 (标题 / 发售日 / 片长 / 片商 / 封面) 暂按普通版取"
        )
        out.append(
            {
                "field": str(MetadataField.TITLE),
                "tag": RULE_REVIEW_EDITION,
                "value": state.result.title,
                "alternative": title_by_key.get(remaster or "", "") or state.result.title,
                "evidence": evidence,
                "reason": f"{RULE_REASON_PREFIX} {RULE_REVIEW_EDITION}: {cause}; 各来源的版次: {kinds_text}",
            }
        )
    elif (gap := conflicting_minutes(state.usable, state.edition_facts)) is not None:  # (fork)
        runtimes = {
            key: data.runtime
            for key, data in evidence_snapshots({k: v for k, v in state.usable.items() if v is not None}).items()
            if data.runtime
        }
        minutes = (state.edition_facts.seconds or 0) / 60
        listed = ", ".join(f"{key} {value} 分" for key, value in runtimes.items())
        out.append(
            {
                "field": str(MetadataField.TITLE),
                "tag": RULE_REVIEW_EDITION,
                "value": state.result.title,
                "alternative": state.result.title,
                "evidence": {key.split(":", 1)[0]: f"{value} 分" for key, value in runtimes.items()},
                "reason": (
                    f"{RULE_REASON_PREFIX} {RULE_REVIEW_EDITION}: {FILE_CONFLICT_TEXT}: 文件 {minutes:.0f} 分, "
                    f"最接近的来源差 {gap:+d} 分 ({listed}); 没有自动下版本结论, 请在影片页的版本里选文件是哪个版本 (在这里处理只改片名, 记不下版本)"
                ),
            }
        )
    return out


def _without_demoted(
    values: dict[str, Any], state: ExecutionState, *, keys: Collection[SourceKey] | None = None
) -> dict[str, Any]:
    """去掉降级站 (同作品、不同商品) 给的按站存放的值; 去掉后一个都不剩时才保留它们.

    ``keys`` 不给时按 ``demoted_keys`` (身份降级 + 版次降级); 给了就只去掉这些站. 来源链接 / 外部 ID / 评分是作品级的引用: 版次与文件不同的站
    (``edition.demoted``) 仍是同一部片, 它们只在商品级字段 (标题、发售日、片长、封面...) 上让位, 链接与外部 ID 照留 (否则文件是特典版时
    DMM / 官网的普通版链接整条消失); 只有身份层降级的站 (另一件商品) 才去掉."""
    drop = state.demoted_keys if keys is None else keys
    kept = {k: v for k, v in values.items() if k not in drop}
    return kept or values


def _foreign_remaster_keys(state: ExecutionState) -> set[SourceKey]:
    """文件不是重制版时, AI 重制版 (``EditionKind.REMASTER``) 的快照: 只作同片参考, 不进外部编号 / 评分 / 来源链接 (有原版的快照时)."""
    edition = state.edition
    if edition is None or edition.target is EditionKind.REMASTER:
        return set()
    return {key for key, kind in edition.kinds.items() if kind is EditionKind.REMASTER}


def _drop_remaster_refs(state: ExecutionState) -> None:
    """(fork, Q325) 兜底站在装配之前就记下了链接和编号 (``_record_source_ref``): 文件不是重制版时收尾再按同一口径去掉重制版的,
    否则联网刮削写回、离线重算又去掉, 来回翻. 去掉后一个不剩时保留."""
    remaster = _foreign_remaster_keys(state)
    for refs in (state.result.external_ids, state.result.source_urls):
        if refs.keys() - remaster:
            for key in remaster & refs.keys():
                del refs[key]


def _disputed_site_names(state: ExecutionState) -> set[str]:
    """来源链接 / 外部编号 / 评分里要让位的存疑站 (名): 锚被质疑 (撤销了排除 / 推迟了扎堆站的排除) 或第一段没定下主群 (平票 / 权威站
    之间分不出对错, ``identity_frozen`` 且主群为空) 时存疑是双向的, 谁对谁错不知道, 不让位 (存疑标记只落在排列靠后的站, 让位会让结果随站点
    顺序变); 否则 (主群已定, 存疑站是没能与锚互相印证的站) 存疑站可能是另一部片, 不当本片的引用."""
    if state.anchor_doubted or state.deferred or (state.identity_frozen and not state.main_sites):
        return set()
    return set(state.disputed)


def _without_keys(values: dict[str, Any], drop: Collection[str]) -> dict[str, Any]:
    """去掉 ``drop`` 里的站给的值; 去掉后一个都不剩时才保留."""
    kept = {k: v for k, v in values.items() if k not in drop}
    return kept or values


def _without_disputed(values: dict[str, Any], state: ExecutionState) -> dict[str, Any]:
    """去掉身份存疑的站给的按站存放的值 (来源链接 / 外部编号); 去掉后一个都不剩时才保留."""
    names = _disputed_site_names(state)
    kept = {k: v for k, v in values.items() if k.split(":", 1)[0] not in names}
    return kept or values


EDITION_COVER_SITES: frozenset[str] = STUDIO_OFFICIAL_SITES - {SiteName.MGSTAGE}
"""(fork) 版次封面认的片商官网: MGStage 是商店 (声明成官方页面只为演员生日分档), 它的图不算."""


def _collect_edition_covers(graph: FetchGraph, state: ExecutionState) -> None:
    """(fork) 只因版次与文件不同而降级的片商官网快照的封面与海报: 多是同一张封套的更大扫描, 交给物化比对后决定用不用.

    身份上有问题的快照 (排除 / held 由 ``usable`` 挡掉, 另一件商品、存疑、图片禁用在这里挡) 与另一版重制的不收; 已在封面候选里的不重复收.
    """
    result = state.result
    result.edition_covers, result.edition_posters = [], {}
    if state.edition is None:
        return
    other = {*state.demoted, *state.image_barred, *_foreign_remaster_keys(state)}
    disputed = _disputed_site_names(state)
    fetched = state.usable
    for node in graph.field_chains[MetadataField.THUMB_URLS]:
        key = node.cache_key
        site = key.split(":", 1)[0]
        if key not in state.edition.demoted or key in other or site in disputed or site not in EDITION_COVER_SITES:
            continue
        data = fetched.get(key)
        if data is None:
            continue
        for url in data.thumb_urls:
            if not url or url in result.thumb_urls or url in result.edition_covers:
                continue
            result.edition_covers.append(url)
            result.item_sources.setdefault("thumb_urls", {})[url] = key
            if poster := next((item for item in data.poster_urls if item), None):
                result.edition_posters[url] = poster
                result.item_sources.setdefault("poster_urls", {}).setdefault(poster, key)


def _redrawn_keys(edition: EditionDecision) -> set[str]:
    """(fork) 版次不同的快照里画面会改的: 它或文件的版次是重制版. 特典版、分割版、再版等是同一套画面."""
    return {key for key in edition.demoted if EditionKind.REMASTER in (edition.kinds.get(key), edition.target)}


def _assemble_aggregate_fields(graph: FetchGraph, state: ExecutionState) -> None:
    """按各字段站点顺序拼接已抓结果. 空值与未返回的站跳过, 不改变相对顺序."""
    _refresh_editions(state)
    fetched = state.usable
    _assemble_url_fields(graph, fetched, state.result, demoted=state.demoted_keys, barred=state.image_barred)
    _collect_edition_covers(graph, state)  # (fork)
    _resolve_release_dates(graph, state)

    extrafanart: dict[str, list[str]] = {}
    for node in graph.field_chains[MetadataField.EXTRAFANART]:
        ck = node.cache_key
        data = fetched.get(ck)
        if data is not None and data.extrafanart and ck not in state.image_barred:
            extrafanart[ck] = data.extrafanart
    redrawn = _redrawn_keys(state.edition) if state.edition is not None else set()  # (fork)
    state.result.extrafanart_urls = order_stills(  # (fork) 画面不改的版次照原顺序, 画面是否相同下载时比
        extrafanart,
        other_product=set(state.demoted),
        other_edition=redrawn,
    )
    state.result.stills_other_edition = sorted(  # (fork)
        k for k in state.result.extrafanart_urls if state.edition is not None and k in state.edition.demoted
    )
    state.result.stills_redrawn = sorted(k for k in state.result.stills_other_edition if k in redrawn)  # (fork)

    scores: list[SourcedScore] = []
    for node in graph.field_chains[MetadataField.SCORE]:
        ck = node.cache_key
        data = fetched.get(ck)
        if data is not None and data.score is not None:
            scores.append(SourcedScore(site=ck, score=normalize_score(data.score, data.score_max)))
    kept = [sc for sc in scores if sc.site not in set(state.demoted)]
    kept = [
        sc for sc in kept if sc.site.split(":", 1)[0] not in _disputed_site_names(state)
    ] or kept  # 身份存疑的站的评分也不用
    remaster = _foreign_remaster_keys(state)
    kept = [sc for sc in kept if sc.site not in remaster] or kept
    state.result.scores = kept or scores  # 降级站的评分是另一件商品的: 别的站都没有评分时才用

    external_ids: dict[str, str] = {}
    source_urls: dict[str, str] = {}
    for ck, data in fetched.items():
        if data is None:
            continue
        if data.external_id and ck not in state.result.external_ids:
            external_ids[ck] = data.external_id
        if data.source_url and ck not in state.result.source_urls:
            source_urls[ck] = data.source_url
    state.result.external_ids.update(
        _without_keys(
            _without_disputed(_without_demoted(external_ids, state, keys=set(state.demoted)), state), remaster
        )
    )
    state.result.source_urls.update(
        _without_keys(_without_disputed(_without_demoted(source_urls, state, keys=set(state.demoted)), state), remaster)
    )


def _keep_stored_refs(state: ExecutionState, snapshots: Mapping[SourceKey, dict]) -> None:
    """(fork) 有快照 (库里的或这次取到的)、而结果里还没有它的链接和站内编号的站, 照记 (剧照等仍在用它): 兜底站走缓存重算时不取数, 或取到 /
    读到了却没被采用, 两条记录路径 (``_collect_refs`` 只在装配时记、``_record_source_ref`` 只记采用的) 都轮不到它. 身份判定挡在外面的、另一版重制的不记.
    这次取到数据的只看这次的判定 (首次抓取与之后的重算结果一致); 库里快照的旧身份标记只在没取到时看."""
    blocked = {*state.excluded, *state.held}
    blocked |= {key for key, report in state.rescue_reports.items() if report.status is RescueStatus.DISCARDED}
    # 本次取到数据的站里, 装配时特意去掉的 (降级、存疑、另一版重制) 不补回来.
    filtered = {*state.demoted, *_foreign_remaster_keys(state)}
    disputed = _disputed_site_names(state)
    # 版次在兜底站取数之前推断, 兜底站的键不在 ``edition.kinds`` 里: 文件不是重制版时对它单独判一次.
    originals = state.edition is not None and state.edition.target is not EditionKind.REMASTER
    for key in dict.fromkeys([*snapshots, *state.fetched]):
        data = state.fetched.get(key)
        stored = snapshots.get(key) or {}
        site = key.split(":", 1)[0]
        if key in blocked or site == SiteName.LOCAL_NFO:
            continue
        if data is not None:
            if key in filtered or site in disputed:
                continue
        else:
            if not stored:  # 这次问了、没取到, 库里也没有
                continue
            mark = stored.get(IDENTITY_MARK)
            released = isinstance(mark, Mapping) and mark.get("state") == "released"
            if mark is not None and not released:
                continue
        if originals and state.edition is not None and key not in state.edition.kinds:
            product = data if data is not None else MediaMetadata(**stored)
            if snapshot_kinds({key: product})[key] is EditionKind.REMASTER:
                state.remaster_unlisted.add(key)  # (fork, Q559)
                continue
        # 这次取到了的按取到的记 (写进库的就是它)
        if url := data.source_url if data is not None else stored.get("source_url"):
            state.result.source_urls.setdefault(key, url)
        if external_id := data.external_id if data is not None else stored.get("external_id"):
            state.result.external_ids.setdefault(key, external_id)


_TITLE_NOISE: ContextVar[Sequence[str]] = ContextVar("title_noise", default=DEFAULT_TITLE_NOISE_PATTERNS)


@contextmanager
def title_noise_patterns(patterns: Sequence[str]) -> Generator[None]:
    """这次聚合用的标题清洗词表 (``ScrapingConfig.title_noise_patterns``); 不设置时用默认词表."""
    token = _TITLE_NOISE.set(tuple(patterns))
    try:
        yield
    finally:
        _TITLE_NOISE.reset(token)


def _clean_cast_actors(actors: list[FilmActor]) -> list[FilmActor]:
    """(fork) 每个演员名过 ``clean_cast_names`` (幂等): 备注去掉、连写拆开 (性别沿用)、清洗后什么都不剩的丢掉, 重复的合并. 干净名单原样返回."""
    known = [a.name for a in actors]
    out: list[FilmActor] = []
    seen: set[str] = set()  # 比对键 (繁简 / 全半角 / 空白都算同一个名字)
    changed = False
    for actor in actors:
        names = clean_cast_names(actor.name, known=known)
        if names != [actor.name]:
            changed = True
        for name in names:
            if (key := match_key(name)) in seen:
                changed = True
                continue
            seen.add(key)
            out.append(actor if name == actor.name else actor.model_copy(update={"name": name}))
    return out if changed else actors


def _normalize_source_text(meta: MediaMetadata, site: str | None = None) -> MediaMetadata:
    """长文本在进入聚合前收成纯文本, 标题开头的本片番号也在这里剥掉 (确定性规则, 第一层快照里的标题也不带);
    标题清洗词表与简介里的宣传套话不在这里去 (第一层快照存来源原文), 取值时去, 见 ``_fill_scalar``.

    归一只有这一处, 因此字段选择、``raw`` 快照与 merge 拿到的都是同一份规范值;
    函数幂等, 与落库钩子重复调用安全.
    """
    meta.plot = normalize_long_text(meta.plot)
    _decode_short_fields(meta)
    meta.title = strip_number_prefix(meta.title, meta.number)
    if site is not None and site.split(":", 1)[0] in CAST_CLEANED_SITES and meta.actors:  # (fork)
        cleaned = _clean_cast_actors(meta.actors)
        if cleaned is not meta.actors:
            meta.keep_original_actors(meta.actors)
            meta.actors = cleaned
    if meta.series:  # (fork)
        # 「(自定义)」是旧库文件夹 / 旧 NFO 的手加标记, 不是系列名的一部分
        meta.series = strip_custom_marker(meta.series)
    return meta


def _decode_short_fields(meta: MediaMetadata) -> None:
    """(fork) 短字段 (标题 / 片商 / 发行商 / 系列 / 导演 / 标签 / 演员名) 的 HTML 实体解码 (幂等); 原先只有简介做了这一步."""
    for name in ("title", "studio", "publisher", "series"):
        value = getattr(meta, name)
        if isinstance(value, str) and value:
            setattr(meta, name, decode_entities(value))
    meta.directors = [decode_entities(item) for item in meta.directors]
    meta.tags = [decode_entities(item) for item in meta.tags]
    for actor in meta.actors:
        actor.name = decode_entities(actor.name)


def _keep_full_cast(meta: MediaMetadata, previous: Any) -> None:
    """(fork) 这次演员名单没取全 (``partial`` 带 cast) 时, 沿用库里同一页上次的完整名单; 标记保留, 下次仍补抓."""
    if page_gaps.CAST not in meta.partial or meta.actors or not isinstance(previous, Mapping):
        return
    if page_gaps.CAST in (previous.get("partial") or ()) or not previous.get("actors"):
        return
    url = str(previous.get("source_url") or "")
    if meta.source_url and normalize_detail_url(url) == normalize_detail_url(meta.source_url):
        meta.actors = MediaMetadata.model_validate({"number": meta.number, "actors": previous["actors"]}).actors


def _contradicts_hint(site: str, meta: MediaMetadata, query: SearchQuery, *, fetched: bool = False) -> bool:
    """有 hint 时, 站点结果与 hint 明显不是同一部片. 旧 NFO 站点的结果不过滤.

    ``fetched``: 这是刚请求到的结果 (不是库里的旧快照). 库里已核实的商品只在这时压过年份线索; 复用旧快照的几条路径照常按线索标旧."""
    hint = query.hint
    if hint is None or site == SiteName.LOCAL_NFO:  # 旧 NFO 站点的结果不拿线索丢弃
        return False
    reason = hint_conflict(meta, hint)
    if reason is None:
        return False
    wanted = preferred_for(query, site)
    # (fork) 刚请求到的就是库里已核实的商品 (线索只用来在候选里挑, 这里已挑定): 冲突只在年份上、片商或演员至少一项相符时不丢掉它
    if (
        fetched
        and wanted is not None
        and same_product(meta.external_id, wanted)
        and year_conflict_corroborated(meta, hint)
    ):
        current().info("hint conflict ignored: the verified content_id was chosen", site=site, reason=reason)
        return False
    current().warning("result dropped: not the film the hint describes", site=site, reason=reason)
    return True


_CACHE_ONLY_SITES: ContextVar[frozenset[str]] = ContextVar("cache_only_sites", default=frozenset())


@contextmanager
def cache_only_sites(sites: Collection[str]) -> Generator[None]:
    """``sites`` 里的站这次只用库里的快照, 不发请求 (没有快照的当没取到, 不记失败): 「只补抓某个站」时其余站用.

    与「爬虫不在映射里」不同, 这些站的缓存快照照常参与聚合; 失败类快照退回旧值 (同 ``retry`` 判定下请求不到的做法).
    """
    token = _CACHE_ONLY_SITES.set(frozenset(sites))
    try:
        yield
    finally:
        _CACHE_ONLY_SITES.reset(token)


_ASKED_RESCUE: ContextVar[frozenset[str]] = ContextVar("asked_rescue_sites", default=frozenset())


@contextmanager
def asked_rescue_sites(sites: Collection[str]) -> Generator[None]:
    """(fork) ``sites`` 里的兜底站这次不看第三段触发条件也请求 (``ScrapePayload.ask_named``)."""
    token = _ASKED_RESCUE.set(frozenset(sites))
    try:
        yield
    finally:
        _ASKED_RESCUE.reset(token)


def with_asked_sites(
    reasons: Sequence[RescueTrigger], names: Sequence[str], eligible: Sequence[str]
) -> tuple[list[RescueTrigger], list[str]]:
    """点名要请求的兜底站并进本次名单; 本来没有触发原因时按共演缺口办 (只补演员), 且只请点名的站."""
    asked = [name for name in eligible if name in _ASKED_RESCUE.get()]
    if not asked:
        return list(reasons), list(names)
    if not reasons:
        return [RescueTrigger.COSTAR_GAP], list(dict.fromkeys([*names, *asked]))
    return list(reasons), list(dict.fromkeys([*names, *asked]))


_REJUDGE_MARKS: ContextVar[bool] = ContextVar("rejudge_identity_marks", default=False)


@contextmanager
def rejudge_identity_marks(enabled: bool = True) -> Generator[None]:
    """块内 (离线重算 / 离线采用: 不请求、只用库里的快照) 只读快照上旧的 ``_identity`` 标记 (排除 / 搁置 / 存疑 / 降级) 不直接沿用:
    去掉标记让快照照常进聚合, 由现行规则的站级身份核对重判, 新的标记随结果写出; 否则放宽后的规则在离线时永远看不到这些站.

    只用快照里的数据与文件信息, 零请求. 站级核对本身不调模型 (大模型只在字段对不上时由处理器另问); 放行记录 (``released``)、
    ``_stale`` 标记照旧. 兜底来源去掉标记后交第三段的身份核对重判 (``_rescue_rejudge_offline``).
    没有 ``reason`` 的旧格式标记 (``is_legacy_mark``) 不论第三段有没有请求那个站都重判一次 (``_rejudge_legacy_marks``)."""
    token = _REJUDGE_MARKS.set(enabled)
    try:
        yield
    finally:
        _REJUDGE_MARKS.reset(token)


_VOID_WITNESS_MARKS: ContextVar[bool] = ContextVar("void_witness_marks", default=False)


@contextmanager
def void_witness_marks(enabled: bool = True) -> Generator[None]:
    """(fork) 块内只读快照上「用旧 NFO 当证人判出来的」旧标记 (``identity.is_nfo_witness_mark``) 去掉, 其余旧标记照旧沿用.
    离线重判与旧标记冲突、退回沿用旧标记重算时用: 旧 NFO 不参与身份判断 (用户 12-19 定), 沿用的只能是站与站之间核对得出的标记."""
    token = _VOID_WITNESS_MARKS.set(enabled)
    try:
        yield
    finally:
        _VOID_WITNESS_MARKS.reset(token)


_FROZEN_RAW: ContextVar[Mapping[str, Any] | None] = ContextVar("frozen_raw", default=None)


@contextmanager
def frozen_snapshots(raw: Mapping[str, Any] | None) -> Generator[None]:
    """库里的全部快照 (不论本次是否用缓存): 没发请求的站 (只补抓别的站 / 登录熔断跳过) 只从这里取旧快照参与聚合.

    非缓存重刮时 ``db_cache`` 是空的, 熔断跳过的站不靠它就拿不到旧快照, 这次聚合就少了这个站.
    """
    token = _FROZEN_RAW.set(raw)
    try:
        yield
    finally:
        _FROZEN_RAW.reset(token)


_FRESH_SITES: ContextVar[frozenset[str]] = ContextVar("fresh_sites", default=frozenset())


_FRESH_HINT: ContextVar[SearchHint | None] = ContextVar("fresh_hint", default=None)


@contextmanager
def fresh_sites(sites: Collection[str], hint: SearchHint | None = None) -> Generator[None]:
    """点名重刮的站 (``ScrapePayload.fresh_sites``): 不借库里旧快照记着的详情页地址, 老老实实搜索 (旧地址可能就是要纠正的错).

    (fork) ``hint``: 离线重算记下的「胜出那部片」的线索 (``ScrapePayload.fresh_hint``): 点名的站第一次请求就带它 (且不带库内已核实的商品偏好,
    那正是选错的片), 不必先取错一次、再由一致性核对重取."""
    token = _FRESH_SITES.set(frozenset(sites))
    hint_token = _FRESH_HINT.set(hint)
    try:
        yield
    finally:
        _FRESH_HINT.reset(hint_token)
        _FRESH_SITES.reset(token)


def _find_snapshot(snapshots: Mapping[str, Any] | None, site: str, lang: Any) -> Any:
    if not snapshots:
        return None
    if lang:
        return snapshots.get(_cache_key(site, lang))
    for key in (site, *(f"{site}:{language}" for language in Language)):
        if key in snapshots:
            return snapshots[key]
    return None


def _known_url(snapshot: Any) -> str | None:
    """库里该站快照记着的详情页地址 (``source_url``): 声明 ``reuse_known_url`` 的来源直接请求它, 省掉搜索那一次请求.

    被判为另一部片 / 身份待审 (``_identity`` 为 excluded / held / disputed / demoted)、与同号分不清 / 线索对不上 (``_stale`` 的固定原因) 的快照,
    地址可能指向别的片, 不用 (统一按 ``retry_decision`` 的 refetch / skip 判).
    """
    if not isinstance(snapshot, Mapping):
        return None
    if retry_decision(snapshot) in ("refetch", "skip"):
        return None
    url = snapshot.get("source_url")
    return url if isinstance(url, str) and url else None


_KNOWN_URL_KEY_FIELDS = ("title", "actors", "studio")


def _with_known_url(
    options: FetchOptions | None, crawler: Any, known_url: str | None, snapshot: Any = None
) -> FetchOptions | None:
    """来源声明要用已知详情页地址 (``Crawler.wants_known_url``) 时, 把地址与旧快照里有值的关键字段带进 ``options``; 其它来源的 ``options`` 原样."""
    if not known_url or not getattr(crawler, "wants_known_url", False):
        return options
    present = (
        tuple(name for name in _KNOWN_URL_KEY_FIELDS if snapshot.get(name)) if isinstance(snapshot, Mapping) else ()
    )
    base = options if options is not None else FetchOptions()
    return dataclasses.replace(base, known_url=known_url, known_fields=present)


def _nfo_tainted_marked(snapshot: Mapping[str, Any]) -> bool:
    """(fork) 排除 / 搁置标记的结论里掺了旧 NFO 当证人 (``is_nfo_tainted_mark``, 已作废; 用户手改锁判出的 ``user_witness`` 不算)."""
    mark = snapshot.get(IDENTITY_MARK)
    return isinstance(mark, Mapping) and mark.get("state") in ("excluded", "held") and is_nfo_tainted_mark(mark)


def _rescue_class_marked(snapshot: Mapping[str, Any]) -> bool:
    """(fork) 排除标记是兜底判定「没核实」留下的 (``rescue_unsure`` / ``rescue_no_reference``), 且结论里没有掺旧 NFO 证人: 离线重判不放行
    (放行后这个站会被选成标题 / 发行日的来源, 整部片报「身份重判冲突」, NHDTB-432 的 hmv). 因冲突被丢的 (``rescue_conflict``) 不在此列, 照旧重判."""
    mark = snapshot.get(IDENTITY_MARK)
    return (
        isinstance(mark, Mapping)
        and str(mark.get("reason") or "") in _RESCUE_MARK_REASONS
        and not _nfo_tainted_marked(snapshot)
    )


def _rescue_conflict_marked(snapshot: Mapping[str, Any]) -> bool:
    """排除标记是兜底结果与参照冲突留下的 (``rescue_conflict``), 且不是用户文件证据 / 手改值定的."""
    mark = snapshot.get(IDENTITY_MARK)
    return (
        isinstance(mark, Mapping)
        and mark.get("reason") == str(RescueReason.CONFLICT)
        and mark.get("basis") not in (WITNESS_BASIS, USER_WITNESS_BASIS)
    )


_RESCUE_MARK_REASONS = frozenset({str(RescueReason.UNSURE), str(RescueReason.NO_REFERENCE)})


#: (fork) 由站与站之间两两比出「不同片」得出的标记依据 (没写 = 普通核对). 别的依据 (用户手改、旧 NFO 证人、文件片长、错片组、没有正面一致等)
#: 光凭两两比对复算不出, 一律照旧算数.
_PAIRWISE_BASES = frozenset({None, "", "confirmed_anchor", "duration_closer", "group_majority", PREFIX_MAKER_BASIS})


def void_rule_marks(raw: Mapping[str, Any]) -> frozenset[str]:
    """(fork) ``raw`` 里被规则改动作废的主站排除 / 搁置标记 (返回快照键): 当初因与 ``conflicts_with`` 各站判为不同片而打, 按现行
    ``compare_views`` 用库里的快照 (去掉标记) 重比, 一个都不再判为不同片.

    没记理由的旧格式标记 (主站的照旧挡, 见 ``is_legacy_mark``)、兜底站与兜底核对打的 (``rescue_*``)、``_PAIRWISE_BASES`` 之外依据的、冲突对象里有旧 NFO 证人的标记不算; 冲突对象的快照缺一个就比不了, 照旧算数."""
    candidates: dict[str, list[str]] = {}
    for key, snap in raw.items():
        mark = snap.get(IDENTITY_MARK) if isinstance(snap, Mapping) else None
        if not isinstance(mark, Mapping) or mark.get("state") not in ("excluded", "held"):
            continue
        conflicts = mark.get("conflicts_with")
        if (
            isinstance(conflicts, list)
            and conflicts
            and WITNESS_SITE not in conflicts
            and not is_legacy_mark(mark)
            and base_site(key) not in RESCUE_SOURCE_IDS
            and mark.get("basis") in _PAIRWISE_BASES
            and mark.get("reason") not in {str(reason) for reason in RescueReason}
        ):
            candidates[key] = conflicts
    if not candidates:
        return frozenset()
    items: list[tuple[str, MediaMetadata | None]] = []
    for key, snap in raw.items():
        if not isinstance(snap, Mapping):
            continue
        try:
            meta = MediaMetadata(**{k: v for k, v in snap.items() if k != IDENTITY_MARK})
        except TypeError, ValueError:
            continue
        items.append((base_site(key), _normalize_source_text(meta, key)))
    views = {view.site: view for view in build_views(items)}
    return frozenset(
        key
        for key, conflicts in candidates.items()
        if (mine := views.get(base_site(key))) is not None
        and all(o in views and compare_views(views[o], mine).relation is not Relation.DIFFERENT for o in conflicts)
    )


def _nfo_witness_marked(snapshot: Mapping[str, Any]) -> bool:
    """(fork) 排除 / 搁置标记是以前用旧 NFO 当证人判出来的 (``is_nfo_witness_mark``, 已作废)."""
    mark = snapshot.get(IDENTITY_MARK)
    return isinstance(mark, Mapping) and mark.get("state") in ("excluded", "held") and is_nfo_witness_mark(mark)


def _legacy_rejudgeable(snapshot: Mapping[str, Any]) -> bool:
    """(fork) 旧格式标记 (``is_legacy_mark``), 且去掉后 ``_stale`` 仍允许使用; 不允许的原样留着, 等重新请求换掉整份快照."""
    return is_legacy_mark(snapshot.get(IDENTITY_MARK)) and _rescue_rejudge_offline(snapshot)


def is_identity_marked_or_noted(snapshot: Mapping[str, Any]) -> bool:
    """快照带需要重判的 ``_identity`` 标记 (排除 / 搁置 / 存疑 / 降级); 放行记录 (``released``) 不算."""
    return IDENTITY_MARK in snapshot and not is_identity_released(snapshot)


def _rescue_rejudge_offline(snapshot: Mapping[str, Any]) -> bool:
    """(fork) 离线重算 (``rejudge_identity_marks``) 时这份兜底快照要不要去掉旧的 ``_identity`` 标记重判: 标记要重判
    (``is_identity_marked_or_noted``), 且去掉标记后 ``_stale`` 仍允许使用 (同号分不清 / 线索对不上 / 冷却中的身份标记不用)."""
    if not is_identity_marked_or_noted(snapshot):
        return False
    bare = {k: v for k, v in snapshot.items() if k != IDENTITY_MARK}
    return retry_decision(bare) not in ("skip", "refetch")


async def _fetch_one(
    node: FetchNode,
    query: SearchQuery,
    crawlers: Mapping[str, CrawlerLike],
    db_cache: Mapping[SourceKey, dict],
    partial_result: AggregatedMetadata | None,
    failures: dict[SourceKey, FailureReason] | None = None,
    clue_mismatch: set[SourceKey] | None = None,
    undecided: set[SourceKey] | None = None,
    stale_fallback: set[SourceKey] | None = None,
    frozen: set[str] | None = None,
    rejudged: set[str] | None = None,  # (fork) 离线重判去掉了旧身份标记的快照键 (``ExecutionState.rejudged_keys``)
    circuit: set[SourceKey] | None = None,
    skip_reasons: dict[str, str] | None = None,
    on_demand: Collection[str] = (),
    live: bool = False,
    observations: list[SiteObservation] | None = None,
    attempts: list[FetchAttempt] | None = None,
) -> tuple[FetchNode, MediaMetadata | None]:
    """取一个节点. ``on_demand`` 里的按需站在前两段 (``live=False``) 只用库里的旧快照, 不发请求; 第三段按触发条件请求时 ``live=True``.

    ``failures`` 给出时, 来源抛 ``SourceError`` 的原因记进它 (键为节点缓存键); 异常照旧由 ``invoke_source`` 吞掉.

    ``observations`` / ``attempts`` 给出时收第一层观测: 真请求拿到快照记进前者 (缓存复用的不收), 没找到 / 与线索对不上 / 出错记进后者.
    没真发请求的跳过 (熔断 / 账号停用 / 预算用完 / 逐请求闸门拦下, ``SKIP_DETAILS``) 不记尝试."""
    site, lang = node.site, node.lang
    bind_contextvars(site=site, lang=lang, number=query.number)

    q = copy.copy(query)
    q.partial_result = partial_result
    if site in _FRESH_SITES.get() and (fresh_hint := _FRESH_HINT.get()) is not None and pinned_url(site) is None:
        q.hint = fresh_hint
        if q.preferred_ids:
            q.preferred_ids = {k: v for k, v in q.preferred_ids.items() if k != site} or None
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

    def _reuse_frozen(
        snap: Mapping[str, Any] | None, *, record_hit: bool = True, keep_marked: bool = False
    ) -> tuple[FetchNode, MediaMetadata | None]:
        """这个站这次没发请求: 库里的快照 (含 ``_stale``) 原样保留, 有可用的照常参与聚合, 记缓存命中; 没有就当没取到, 什么都不记."""
        if (
            snap
            and site in RESCUE_SOURCE_IDS
            and site not in on_demand
            and (
                (is_rescue_rejudgeable(snap) and not _REJUDGE_MARKS.get())
                or (
                    keep_marked
                    and _REJUDGE_MARKS.get()
                    and (_nfo_tainted_marked(snap) or _rescue_conflict_marked(snap))
                    and _rescue_rejudge_offline(snap)
                )
            )
        ):
            # 兜底结果上次只因证据不够被丢 (没有冲突): 只读快照时按现行规则重新判一遍 (第三段的身份核对), 标记随新判定重写; 不记冻结.
            # (fork) 离线重算 (``rejudge_identity_marks``): 兜底站结果没核实 (``rescue_unsure`` / ``rescue_no_reference``) 的排除标记不放行 (放行后会被选成
            # 标题 / 发行日的来源, 与旧标记冲突, NHDTB-432 的 hmv); 因冲突被丢的 (``rescue_conflict``, 参照里后来清掉了占位名等) 照旧按现行规则重判;
            # 掺了旧 NFO 证人的 (``_nfo_tainted_marked``) 去标记重判; ``_stale`` 不让用的 (``_rescue_rejudge_offline``) 与用户手改锁判出的排除照旧.
            try:
                return node, _normalize_source_text(
                    MediaMetadata(**{k: v for k, v in snap.items() if k != IDENTITY_MARK}), site
                )
            except TypeError:
                return node, None
        if frozen is not None:
            frozen.add(site)
        if (
            keep_marked
            and snap
            and (
                (_REJUDGE_MARKS.get() and not _rescue_class_marked(snap))
                or (_VOID_WITNESS_MARKS.get() and _nfo_witness_marked(snap))
            )
            # (fork) 兜底站的旧格式标记也走这里: 去掉后与没标记的兜底快照一样交第三段核对
            and (site not in RESCUE_SOURCE_IDS or (_REJUDGE_MARKS.get() and _legacy_rejudgeable(snap)))
            and is_identity_marked_or_noted(snap)
        ):
            # 离线重算: 旧的身份标记按现行规则重判 (见 ``rejudge_identity_marks``), 去掉标记后 ``_stale`` 照旧决定能不能用.
            snap = {k: v for k, v in snap.items() if k != IDENTITY_MARK}
            if rejudged is not None:
                rejudged.add(node.cache_key)  # (fork) 写库时旧标记让位给这次的判定 (``StalePlan.rejudged_sites``)
        elif keep_marked and snap and needs_refetch_mark(snap) and not is_identity_marked(snap):
            # (只读快照的站, 不含按需站前两段) 降级 (同作品、不同商品) / 存疑的快照: 数据本来就当证据照常用, 「缓存模式重新请求」只是为了修错商品; 这次不请求, 就别把它整站丢掉
            # (作品级字段 ── 导演 / 系列 / 演员 / 评分 / 链接 ── 全靠它), 去掉标记按现行规则重新判一遍. 排除 / 身份未定的 (另一部片) 照旧不进聚合.
            bare = {k: v for k, v in snap.items() if k != IDENTITY_MARK}
            if retry_decision(bare) not in ("skip", "refetch"):
                snap = bare
        if not snap or retry_decision(snap) in ("skip", "refetch"):
            return node, None  # 被判为另一部片 / 身份待审的快照不进聚合 (库里照旧保留)
        try:
            meta = MediaMetadata(**snap)
        except TypeError:
            return node, None
        if _contradicts_hint(site, meta, query):
            return node, None  # 对不上线索的快照不参与聚合, 也不改库里的标记
        if record_hit:
            current().note_cache_hit(node.cache_key)
        return node, _normalize_source_text(meta, site)

    stored = cached or _find_snapshot(_FROZEN_RAW.get(), site, lang)
    known_url = None if site in _FRESH_SITES.get() else _known_url(stored)
    pin = pinned_url(site)  # (fork) 用户指定的详情页: 不搜索, 直接取这一页
    if site in _CACHE_ONLY_SITES.get():
        return _reuse_frozen(stored, keep_marked=True)
    if site in on_demand and not live:
        # 按需站前两段不请求 (第三段才按触发条件决定), 有旧快照照常参与字段聚合; 不记缓存命中 (不是这次的取回结果).
        return _reuse_frozen(stored, record_hit=False)

    raw_cached = cached
    # 带 _stale 的旧快照 (aggregate/stale.py::retry_decision): 同号分不清 / 线索对不上的不当缓存、重新请求且失败也不退回;
    # 失败类在冷却期内照常复用 (不请求), 冷却已过与非失败类 (站点回到路由里了) 先重新请求一次, 请求不到才退回旧快照 (记入 stale_fallback).
    retry_first = False
    if pin and cached:  # (fork) 用户指定的详情页: 快照不是这一页就先重新请求
        plan, retry_first = pinned_cache_plan(cached, pin)
        cached = dict(plan) if plan is not None else None
    elif cached:
        decision = retry_decision(cached)
        if decision == "skip":
            # 上次判为另一部片 / 身份未定 (_identity), 又在失败冷却期内: 不请求也不复用; 任务摘要里记一笔, 说明这个站本次没数据的原因.
            current().info("site skipped: identity-marked snapshot in failure cooldown", site=site, lang=lang)
            current().record_site_outcome(
                site=node.cache_key,
                outcome=SiteOutcomeKind.FAILED,
                detail=SKIPPED_IDENTITY_COOLING_DETAIL,
            )
            return node, None
        if decision == "refetch":
            # (fork) 一致性核对已经把这个站判成选错了片、按胜出那部片的线索处置过 (``_consensus``): 缓存模式不再为它重新请求,
            # 胜出的片变了由一致性核对再处置 (点名重刮的站照常请求, 见下)
            if not (_consensus_note(cached) and site not in _FRESH_SITES.get() and _identity_excluded_only(cached)):
                cached = None
        elif decision == "retry":
            retry_first = True
        elif needs_same_number_recheck(
            cached,
            query.file_duration,
            bool(getattr(crawlers.get(site), "picks_by_file_evidence", False)),
            # (fork) 旧 NFO 的快照不是网上来源, 不参与判断 (用户 12-19 定)
            [
                snap
                for key, snap in db_cache.items()
                if isinstance(snap, Mapping) and key.split(":", 1)[0] != SiteName.LOCAL_NFO
            ],
            local=bool(getattr(crawlers.get(site), "local_mirror", False)),
        ):
            # (fork) 旧代码只取第一条留下的快照, 有可能是同号另一部片的迹象: 先重新请求一次按证据挑 (请求不到才退回旧快照).
            current().info("site snapshot not picked by file duration, refetching", site=site, lang=lang)
            retry_first = True
            q.preferred_ids = _without_preference(q.preferred_ids, site)  # (fork) 钉住库里那一版就等于没重挑

    if cached and site in _FRESH_SITES.get():
        # 点名重刮 (fresh_sites) 的站: 先请求新的, 请求成功才替换旧快照; 请求失败 (取不到 / 被盾 / 超时) 退回旧快照并记
        # stale_fallback (库里保留旧快照并打失败标记, 带时间与原因), 不让这个站在这次聚合里整票缺席.
        # 旧快照被判成另一部片 / 身份待审 (``refetch``, 上面已置 None) 的不在此列, 照现有规则处理.
        retry_first = True

    def _use_cached(*, hit: bool) -> tuple[FetchNode, MediaMetadata | None] | None:
        try:
            meta = MediaMetadata(**cached or {})
        except TypeError:
            current().warning("reuse snapshot failed, refetch", site=site, lang=lang, exc_info=True)
            return None
        # 线索判定先于缓存命中记账: 对不上的快照不算命中 (库里按线索对不上标旧, 不是原样保留).
        if _contradicts_hint(site, meta, query):
            if clue_mismatch is not None:
                clue_mismatch.add(node.cache_key)
            return node, None
        if hit:
            current().note_cache_hit(node.cache_key)
        elif stale_fallback is not None:
            stale_fallback.add(node.cache_key)
            if site in _FRESH_SITES.get():
                current().warning(
                    "fresh site refresh failed, falling back to the stored snapshot",
                    site=site,
                    lang=lang,
                    reason=str(failures.get(node.cache_key)) if failures and node.cache_key in failures else None,
                )
        return node, _normalize_source_text(meta, site)

    if cached and not retry_first and (reused := _use_cached(hit=True)) is not None:
        return reused

    crawler = crawlers.get(site)
    if crawler is None:
        if retry_first and (reused := _use_cached(hit=False)) is not None:
            return reused
        return node, None

    circuit_skipped: list[SourceKey] = []

    captured: list[CapturedPage] = []
    searched: list[CapturedPage] = []
    notes: list[str] = []  # (fork) 来源对这次取回的备注
    probe_errors: list[tuple[int | None, str]] = []  # (fork) 直接开详情页没请求成的
    started_at = time.monotonic()
    clear_exit()  # (fork) 之后 ``last_exit`` 只认这次取回发出的请求

    def _attempt(
        outcome: str,
        reason: str | None = None,
        http_status: int | None = None,
        mark: str | None = None,  # (fork, Q487) 见 ``attempt_marks``
    ) -> None:
        # (fork) 有一个直接开页的候选没请求成: 不能记成「没有这部片」 (否则有效期内不再去问)
        missed = outcome == "miss"
        if missed and probe_errors:
            outcome = "error"
            http_status, reason = next((p for p in probe_errors if p[0] is not None), probe_errors[0])
        if attempts is not None:
            attempts.append(
                FetchAttempt(
                    key=node.cache_key,
                    outcome=outcome,
                    fetched_at=datetime.now(UTC),
                    reason=reason,
                    # 没找到时连搜索阶段的请求 (网址、状态码、页面) 一并记, 事后能分清「下架」与「搜索串错了」; 命中时不存搜索页.
                    pages=[*searched, *captured] if missed else list(captured),
                    duration_ms=round((time.monotonic() - started_at) * 1000),
                    http_status=http_status,
                    note="; ".join([*([mark] if mark else []), *notes]) or None,  # (fork)
                    exit=last_exit(),  # (fork)
                )
            )

    request_failed = False  # (fork, Q594) 请求没做成 (不含「没有这部片」)

    async def _fetch() -> MediaMetadata | None:
        nonlocal request_failed
        # (fork) 上次明确答复「没有」且还在有效期内: 直接沿用, 不发请求也不记尝试 (``sources.answered``)
        if (
            pin is None
            and node.cache_key in known_misses()
            and site not in _FRESH_SITES.get()
            and not (q.preferred_ids and site in q.preferred_ids)
        ):
            if failures is not None:
                failures[node.cache_key] = FailureReason.NOT_FOUND
            raise SourceError(FailureReason.NOT_FOUND, detail=REMEMBERED_MISS)
        try:
            with collect_details() as collector:
                try:
                    found = await (
                        fetch_pinned(crawler, pin, q, options)  # (fork) 用户指定的详情页
                        if pin
                        else crawler.fetch(q, _with_known_url(options, crawler, known_url, stored))
                    )
                finally:
                    captured.extend(collector.pages)
                    searched.extend(collector.search.pages)
                    notes.extend(collector.notes)  # (fork)
                    probe_errors.extend(collector.probe_errors)
        except SourceError as exc:
            request_failed = exc.reason is not FailureReason.NOT_FOUND
            if failures is not None:
                failures[node.cache_key] = exc.reason
            if exc.detail == BROWSER_PAUSED_DETAIL:
                # (fork, Q229) 浏览器池因连续过盾失败暂停了这个来源: 没发请求. 第一层不记尝试; 门的时间钟记原因, 兜底报告据此写
                # ``browser_paused`` (记失败行、恢复后补抓, 不计站点健康).
                if (clock := current_queue_clock()) is not None:
                    clock.abort = BROWSER_PAUSED_DETAIL
                raise
            if exc.detail in SKIP_DETAILS:
                # 熔断 / 账号停用 / 请求预算用完 / 逐请求闸门拦下: 都是「没发请求」, 同样冻结 (原因记进 skip_reasons, 第二层逐站结论据此标注);
                # 第一层 fetch_attempts 只记真发出去的请求, 这里不写.
                circuit_skipped.append(node.cache_key)
                if circuit is not None:
                    circuit.add(node.cache_key)
                if skip_reasons is not None and exc.detail is not None:
                    skip_reasons[site] = exc.detail
                raise
            status, mark = attempt_marks(exc.detail, exc.http_status)  # (fork, Q487)
            _attempt(
                "miss" if exc.reason is FailureReason.NOT_FOUND else "error",
                REUSED_MISS_DETAIL
                if exc.detail == REUSED_MISS_DETAIL
                else str(exc.reason),  # (fork) 靠留存页判的未命中
                status,
                mark,
            )
            raise
        except Exception as exc:
            request_failed = True
            _attempt("error", type(exc).__name__)
            raise
        if found is None:
            _attempt("miss")
            return None
        # 同号有兄弟条目时, 站点给的可能是另一部片: 与 hint 对不上的结果按没找到处理.
        # (fork) 用户指定的页不在这里丢: 交身份核对记存疑.
        if not pin and _contradicts_hint(site, found, query, fetched=True):
            if clue_mismatch is not None:
                clue_mismatch.add(node.cache_key)
            _attempt("clue_mismatch")
            return None
        return found

    with node_undecided_scope() as seen_undecided:
        fetched = await invoke_source(node.cache_key, _fetch)
    if fetched is None and any(note.get("site") == site for note in seen_undecided):
        # 同号有几部片、来源挑不出这次要的哪一部: 不是请求失败, 旧快照可能就是另一部片, 不能退回; 这个站本次不供值, 快照标「同号分不清」.
        if undecided is not None:
            undecided.add(node.cache_key)
        return node, None
    if fetched is None:
        if circuit_skipped:
            # 登录熔断跳过 = 没发请求: 不是失败, 库里的快照与标记原样保留 (任务里仍记一条 login_required / circuit_open 供查看).
            # 熔断跳过没有「缓存命中」可记 (同一节点的 outcome 只留 FAILED / login_required / circuit_open 一条).
            return _reuse_frozen(raw_cached or _find_snapshot(_FROZEN_RAW.get(), site, lang), record_hit=False)
        if (
            retry_first
            and node.cache_key not in (clue_mismatch or ())
            and (reused := _use_cached(hit=False)) is not None
        ):
            return reused
        # (fork, Q594) 强制刷新 (这次没带缓存) 时站点请求失败: 退回库里它自己的旧快照 (同点名重刮), 不让它整票缺席、字段临时改取别的站.
        if request_failed and raw_cached is None and pin is None and node.cache_key not in (clue_mismatch or ()):
            old = _find_snapshot(_FROZEN_RAW.get(), site, lang)
            if old and retry_decision(old) not in ("skip", "refetch"):
                cached = dict(old)
                if (reused := _use_cached(hit=False)) is not None:
                    return reused
        return node, None
    normalized = _normalize_source_text(fetched, site)
    _keep_full_cast(normalized, raw_cached or _find_snapshot(_FROZEN_RAW.get(), site, lang))  # (fork)
    if (
        query.file_duration is not None
        and getattr(crawler, "picks_by_file_evidence", False)
        and not normalized.same_number_check
        and not _took_preference(q.preferred_ids, site, normalized)  # (fork) 钉选得来的没有按证据挑过
    ):
        # (fork) 知道文件时长、来源按证据挑过同号的哪一部: 快照记下, 缓存模式据此不再重新请求 (见 aggregate/same_number_cache).
        normalized.same_number_check = same_number_check_note(query.file_duration)
    if normalized.source_url and site != SiteName.LOCAL_NFO:
        # 去掉搜索名次等跟踪参数 (dmm 的 ``i3_ord``): 同一部片内容不变时每次刮削的 payload 哈希才稳定. 这个规范值同时进 raw
        # 与第一层快照, 两层算哈希用的是同一份, 口径不变. 旧 NFO (local_nfo) 没有页面, ``source_url`` 是它唯一留着的原网址: 不规范化.
        normalized.source_url = normalize_detail_url(normalized.source_url)
    if observations is not None:
        if not captured and site not in NON_HTTP_SITES:
            # 运行时守卫: HTTP 站取到了结果却没有任何页面, 说明有爬虫路径漏截 (命中进程缓存等); 任务摘要的 ``pages_missing_sites`` 同源
            current().warning("observation without page", site=site, key=node.cache_key)
        # 真请求拿到的快照 (与随后写进 raw 的同一份规范值, 标记另加); 旁路收集, 不影响取值.
        observations.append(
            SiteObservation(
                key=node.cache_key,
                payload=normalized.source_dump(),
                detail_url=normalized.source_url or _http_page_url(captured),
                fetched_at=datetime.now(UTC),
                pages=list(captured),
                duration_ms=round((time.monotonic() - started_at) * 1000),
            )
        )
    return node, normalized


def _without_preference(preferred: dict[str, str] | None, site: str) -> dict[str, str] | None:
    """(fork) 去掉这个站的「库里已核实编号」偏好."""
    return {name: value for name, value in (preferred or {}).items() if name != site} or None


def _took_preference(preferred: Mapping[str, str] | None, site: str, found: MediaMetadata) -> bool:
    """(fork) 这次结果就是偏好指的那一个商品 (编号原样相同, 不忽略补零: r18 的通販与配信只差补零)."""
    wanted = (preferred or {}).get(site)
    if wanted is None:
        return False
    if "://" in wanted:
        return same_product(found.external_id, wanted)
    return str(found.external_id or "").strip().lower() == wanted.strip().lower()


def _http_page_url(pages: Sequence[CapturedPage]) -> str | None:
    """快照键用的退回网址: 最后一份 HTTP 页面 (``origin_kind is None``) 的网址, 没经过引擎规范化, 先打码. 本机文件与镜像库的页面不算 (网址不是详情页)."""
    http_pages = [p for p in pages if p.origin_kind is None]
    return redact_stored_url(http_pages[-1].final_url or http_pages[-1].url) if http_pages else None


@dataclass
class RescueCandidate:
    """第三段里通过身份核对的兜底结果, 等全部请求完再交叉验证、采用."""

    node: FetchNode
    data: MediaMetadata
    wanted: frozenset[MetadataField]
    """这个站允许补且请求前仍为空的字段."""
    allowed: frozenset[MetadataField] = frozenset()
    """这个站允许补的字段 (已减去字段黑名单与锁定字段), 不论请求前空不空."""

    @property
    def key(self) -> SourceKey:
        return self.node.cache_key


async def _guarded_rescue(
    graph: FetchGraph,
    state: ExecutionState,
    query: SearchQuery,
    crawlers: Mapping[str, CrawlerLike],
    snapshots: Mapping[SourceKey, dict],
    rescue_sites: Collection[SourceName],
    *,
    load_rules: LoadRules | None,
    queried: set[tuple[FacetKind, str]],
    rules: RulesByKind | None,
    rescue_fields: Mapping[str, Collection[MetadataField]] | None = None,
    on_progress: ProgressCallback | None = None,
    field_total: int = len(SCALAR_FIELDS),
    load_actor_identity: LoadActorIdentity | None = None,
    check_costar_identity: CheckCostarIdentity | None = None,
) -> None:
    """第三段不影响前两段: 任何意外都只记日志, 已定的取值保持原样; 各站并发取回, 取回阶段限时 ``RESCUE_TIMEOUT`` 秒, 到时已取回并通过核对的结果照样交叉验证并采用.

    ``rescue_sites`` 的顺序即请求顺序 (集合按站名排序). ``rescue_fields`` 是各兜底站允许补的字段 (调用方已减去字段黑名单与锁定字段);
    省略时不限, 一个字段都不许补的站不请求.
    """
    ordered = (
        sorted(str(site) for site in rescue_sites)
        if isinstance(rescue_sites, set | frozenset)
        else [str(s) for s in rescue_sites]
    )
    allowed = {
        name: frozenset(ALL_FIELDS if rescue_fields is None else rescue_fields.get(name, ())) for name in ordered
    }
    unavailable = {
        name: "no_allowed_fields" for name in dict.fromkeys(ordered) if name in crawlers and not allowed[name]
    }
    # (fork) 只读快照的兜底站 (只补抓指定站 / 按部分重刮) 也留在名单里: ``_fetch_one`` 对它们只复用库里快照 (记入 ``frozen_sites``), 不发请求.
    names = [name for name in dict.fromkeys(ordered) if name in crawlers and allowed[name]]
    if not names:
        # 没有兜底来源可请求: 前两段只有单个站点组列了的共演 (主合并不再单凭一个站点组并进名单, Q178) 仍要记成待审, 不能无声无息消失.
        try:
            if (
                state.costar_record
                and has_non_male_actor(state.result)
                and _costar_gap(graph, state)
                and not state.costar_triggered
            ):
                state.costar_triggered = True
                await _supplement_costars(graph, state, load_actor_identity, check_costar_identity)
        except Exception:
            current().exception("costar supplement failed", number=query.number)
        return
    try:
        await _collect_rescue(
            graph,
            state,
            query,
            crawlers,
            snapshots,
            names,
            load_rules,
            queried,
            rules,
            allowed,
            unavailable,
            on_progress,
            field_total,
            load_actor_identity,
        )
    except Exception:
        current().exception("rescue phase failed", number=query.number, sites=names)
    try:
        await _adopt_rescue(graph, state, load_rules, queried, rules, load_actor_identity, check_costar_identity)
    except Exception:
        current().exception("rescue adoption failed", number=query.number, sites=names)
    try:
        _adopt_mgs_runtime(state)
    except Exception:
        current().exception("mgs runtime adoption failed", number=query.number)
    try:
        await _dmm_cdn_fallback(state, crawlers)
    except Exception:
        current().exception("dmm cdn image fallback failed", number=query.number)
    _resolve_release_dates(graph, state)  # (fork) 兜底站的日期也进实体日的取值, 不只补空字段
    _merge_on_demand_scores(state)
    try:
        await _supplement_costars(graph, state, load_actor_identity, check_costar_identity)
    except Exception:
        current().exception("costar supplement failed", number=query.number)
    try:
        _upgrade_given_cast(state)  # (fork)
    except Exception:
        current().exception("given-name cast upgrade failed", number=query.number)


def _ref_actors(view: SiteView) -> list[FilmActor]:
    """参照站视图里的演员名 (查演员库用)."""
    return [FilmActor(name=name) for name in view.actor_names]


def _rescue_empty_fields(state: ExecutionState) -> frozenset[MetadataField]:
    """第三段要补的空字段 (``empty_fields``). (fork) 库内系列统计读取失败、库里本片已有系列时, 系列不算缺 (落库保持库里现值)."""
    empty = empty_fields(state.result)
    census = state.series_census
    if census is not None and census.keeps_stored:
        return empty - {MetadataField.SERIES}
    return empty


async def _collect_rescue(
    graph: FetchGraph,
    state: ExecutionState,
    query: SearchQuery,
    crawlers: Mapping[str, CrawlerLike],
    snapshots: Mapping[SourceKey, dict],
    names: Sequence[str],
    load_rules: LoadRules | None,
    queried: set[tuple[FacetKind, str]],
    rules: RulesByKind | None,
    allowed: Mapping[str, frozenset[MetadataField]],
    unavailable: Mapping[str, str],
    on_progress: ProgressCallback | None,
    field_total: int,
    load_actor_identity: LoadActorIdentity | None = None,
) -> None:
    """第三段请求阶段: 前两段结束后, 缺关键字段 (或权威站无结果) 时把允许字段里有空的兜底来源**全部**请求, 逐个做身份核对.

    不再「找到第一个就停」: 通过核对的结果留在 ``state.rescue_candidates``, 全部请求完由 ``_adopt_rescue`` 交叉验证后才补字段.
    后请求的站拿前面通过核对的兜底结果也当参照 (按路由顺序依次核对). 各站并发取回, 各自仍受主机门限速. 站内查无此片 (``SourceError(NOT_FOUND)``) 不算失败站.
    """
    # 演员「空」= 没有非男优: 判断前先借各站性别, 否则只因没标性别就被当成缺演员.
    _fill_actor_genders(state.result, _gender_sources(state))
    chain = [(node.site, node.cache_key) for node in graph.field_chains[MetadataField.TITLE]]
    skipped = {node.cache_key for node in state.skipped_by_prefix}
    reasons = triggers(state.result, chain, state.usable, AUTHORITATIVE_SITES, skipped)
    stale_actors = _actors_from_stale(state)
    if stale_actors and RescueTrigger.NO_ACTORS not in reasons:
        reasons.append(RescueTrigger.NO_ACTORS)  # 名单只有退回的旧快照给的: 照没有新值算, 请兜底来源核一次
    # 按需站 (``SiteConfig.on_demand``) 的触发条件: 与兜底来源相同 (权威来源没结果 / 关键字段有空), 去掉共演缺口, 再加上本次站级身份核对有
    # disputed / held (需要第三方佐证). 评分单独不触发.
    on_demand_reasons = [*reasons, *([RescueTrigger.IDENTITY_UNSETTLED] if state.held or state.disputed else [])]
    # (fork) 片长对不上文件、番号归 MGS、mgstage 没有结果: 只请 wayback_mgstage 核对 MGS 配信版片长 (按需, 不借别的触发).
    runtime_probe = runtime_unmatched(
        query.number,
        state.witness.file_duration if state.witness is not None else None,
        {
            key.split(":", 1)[0]: data.runtime
            for key, data in state.usable.items()
            if data is not None and key.split(":", 1)[0] != SiteName.LOCAL_NFO
        },
        MGS_RUNTIME_SITES,
    )
    if runtime_probe:
        reasons.append(RescueTrigger.RUNTIME_UNMATCHED)
    # 名单不空时: 前两段有来源列了不在名单里的非男共演, 就请演员来源核实 (补充共演, 见 ``_supplement_costars``).
    costar_gap = approved_missing = cache_only = cached_full_cast = stored_gap = False
    try:
        cached_full_cast = any(
            name in COMPLETE_CAST_SITES and _find_snapshot(snapshots, name, None) is not None for name in names
        )
        if state.costar_supplement and has_non_male_actor(state.result):
            costar_gap = _costar_gap(graph, state, cached_full_cast=cached_full_cast)
            if not costar_gap:
                # (fork) 前两段一致时再看第三段站点库里的快照 (``_stored_costar_gap``): 名字先查演员库, 同一人的别名不算缺口
                stored = _stored_cast_sources(
                    snapshots,
                    [n for n in names if n in COMPLETE_CAST_SITES and n not in state.on_demand_sites],
                )
                await _load_names_identity(load_actor_identity, state, [actors for _, actors in stored])
                # (fork, Q290) 只写名的署名与全名名单一个名字都不共有, 上面的比对当它是另一部片; 库里快照凑得出换全名就同样要请这些站核一次
                costar_gap = stored_gap = _stored_costar_gap(graph, state, stored) or (
                    upgrade_given_cast(state.result.actors, stored, state.actor_identity) is not None
                )
        approved_missing = bool(state.costar_supplement and state.approved_costars and _approved_missing(graph, state))
    except Exception:
        # 共演核实出错只影响共演: 当作没有缺口, 第三段按别的触发原因照常进行.
        current().exception("costar gap check failed", number=query.number)
        costar_gap = approved_missing = stored_gap = False
    if costar_gap and cached_full_cast and state.costar_narrow:
        # 官方名单已齐全、只因站点已有缓存快照才进第三段: 只用有缓存的站, 没缓存的不联网.
        # (fork) 缺口只是库里快照看出来的 (``stored_gap``) 也一样: 只请有快照的站
        cache_only = stored_gap or official_cast_settled(
            _front_sources(graph, state), state.result.actors, state.actor_identity
        )
    if costar_gap or approved_missing:
        reasons.append(RescueTrigger.COSTAR_GAP)
        state.costar_triggered = True
        state.costar_approved_missing = approved_missing
    on_demand = state.on_demand_sites
    eligible = list(names)  # (fork)
    # 旧快照被判为要重新核对的按需站 (带 held / disputed / demoted 标记、或固定原因的 _stale): 它没进聚合, 单独触发一次复查.
    stale_sites = {
        name
        for name in names
        if name in on_demand
        and retry_decision(_find_snapshot(snapshots, name, None) or _find_snapshot(_FROZEN_RAW.get(), name, None))
        == "refetch"
    }
    if not on_demand_reasons:
        # 按需站没触发: 不请求, 库里的旧快照冻结原样保留 (``_freeze_unrequested_on_demand``), 报告里写明原因.
        for name in names:
            if name in on_demand and name not in stale_sites:
                state.rescue_reports[name] = RescueSiteReport(name, name, RescueStatus.SKIPPED, ON_DEMAND_NOT_TRIGGERED)
        names = [name for name in names if name not in on_demand or name in stale_sites]
    if not reasons:
        names = [name for name in names if name in on_demand]  # 兜底来源本次不触发; 按需站另有触发条件
    elif reasons == [RescueTrigger.RUNTIME_UNMATCHED]:
        names = [name for name in names if name == SiteName.WAYBACK_MGSTAGE or name in on_demand]
    reasons, names = with_asked_sites(reasons, names, eligible)  # (fork)
    if RescueTrigger.COSTAR_GAP in reasons:
        state.costar_triggered = True
    if not names:
        return
    trigger_reasons = [str(r) for r in reasons]
    current().info("rescue triggered", number=query.number, triggers=trigger_reasons, sites=list(names))
    for name, why in unavailable.items():
        state.rescue_reports[name] = RescueSiteReport(name, name, RescueStatus.SKIPPED, why)
    # 前两段完全没有可比的数据时也照常请求兜底站 (主链全落空的片, 例如 DMM 下架 + 各站没收): 此时每个兜底结果拿别的独立兜底站互相印证,
    # 凑不够就转身份待审 (``_judge_without_reference``), 不写入影片字段; 旧 NFO 不当参照.
    if not _comparable(_rescue_references(graph, state)):
        current().info("rescue without reference, sites cross-check each other", number=query.number, sites=list(names))
    partial = copy.deepcopy(state.result)
    # 只因共演缺口触发时只让兜底站补演员, 不借机把别的空字段也补了.
    only_costar = reasons == [RescueTrigger.COSTAR_GAP] and not approved_missing
    base_empty = _rescue_empty_fields(state) | ({MetadataField.ACTORS} if stale_actors else set())
    # (fork) 只为共演缺口请求兜底站时也顺带补系列: 系列不再取旧 NFO, 网上只有兜底站 (avbase 等) 给了系列时不能因为「只补演员」而空着.
    empty = frozenset({MetadataField.ACTORS} | (base_empty & {MetadataField.SERIES})) if only_costar else base_empty
    if costar_gap or approved_missing:
        empty = empty | {MetadataField.ACTORS}
    identity_wanted = state.held or state.disputed
    nodes = [FetchNode(site=name, lang=None) for name in names]
    kept = _drop_unrouted(state, nodes, query, crawlers, snapshots, partial)
    for node in nodes:
        if node not in kept:
            state.rescue_reports[node.cache_key] = RescueSiteReport(
                node.site, node.cache_key, RescueStatus.SKIPPED, "number_routing"
            )
    wanted_by_key: dict[SourceKey, frozenset[MetadataField]] = {}
    allowed_by_key: dict[SourceKey, frozenset[MetadataField]] = {}
    trigger_by_key: dict[SourceKey, list[str]] = {}
    asked: list[FetchNode] = []
    # (fork) 任务点名的站一定要问: 下面「用不着问」的各条都不适用于它. 结果照旧过身份核对; 补字段只补空的, 但它给的日期照样参与计票,
    # 剧照排在最后备用. 能给演员的点名站一并核对名单 (问到了就当次核对, 不等下次重算).
    named = _ASKED_RESCUE.get()
    for node in kept:
        if only_costar and node.site in ARCHIVE_RESCUE_SITES and node.site not in named:
            # 只为核实共演时不查存档站: 存档里的 DMM 旧页与 dmm 同源 (不是独立来源), 官网旧页也要看存档有没有留着, 而存档门每 4 秒一次, 批量刮削会排长队.
            state.fetched[node.cache_key] = None
            state.rescue_reports[node.cache_key] = RescueSiteReport(
                node.site, node.cache_key, RescueStatus.SKIPPED, "costar_archive"
            )
            continue
        if (
            only_costar
            and state.costar_narrow
            and node.site not in named  # (fork)
            and node.site not in on_demand
            and (
                node.site not in COMPLETE_CAST_SITES
                or (cache_only and _find_snapshot(snapshots, node.site, None) is None)
            )
        ):
            # (fork) 只因共演缺口触发时, 给不出完整演员表的站不请求 (``costar_gate``)
            state.fetched[node.cache_key] = None
            state.rescue_reports[node.cache_key] = RescueSiteReport(
                node.site, node.cache_key, RescueStatus.SKIPPED, NOT_FULL_CAST
            )
            continue
        # 按需站只看自己的触发条件 (不借共演缺口的光); 只因身份存疑才请求时 (没有要补的字段) 取回结果只用来核对身份、留作佐证.
        is_on_demand = node.site in on_demand
        stale_wanted = node.site in stale_sites
        wanted = allowed[node.site] & (base_empty if is_on_demand else empty)
        if node.site in EMPTY_CAST_ONLY_SITES and MetadataField.ACTORS not in base_empty:  # (fork)
            wanted = wanted - {MetadataField.ACTORS}
        if node.site == SiteName.WAYBACK_MGSTAGE:
            # (fork) 只在片长对不上时请求, 且只补片长 (快照里的其它字段只供身份核对).
            if not runtime_probe:
                state.fetched[node.cache_key] = None
                state.rescue_reports[node.cache_key] = RescueSiteReport(
                    node.site, node.cache_key, RescueStatus.SKIPPED, "runtime_not_needed"
                )
                continue
            # (fork) 简介为空时也补简介: 这页就是文件对应的 MGS 配信版 (含特典) 的商品页, 简介比旧 NFO 里存的更可靠 (旧 NFO 不是真源); 其它字段只供核对.
            wanted = frozenset({MetadataField.RUNTIME}) | (wanted & {MetadataField.PLOT})
        if node.site in named and MetadataField.ACTORS in allowed[node.site]:  # (fork)
            wanted = wanted | {MetadataField.ACTORS}
            state.costar_triggered = True
        if not wanted and node.site not in named and not (is_on_demand and (identity_wanted or stale_wanted)):
            # 它能补的字段都已有值: 记成已处理的空结果, 不发请求.
            # (fork) 按需站只记报告, 不动 ``state.fetched``: 旧快照留在 usable 与 raw 里由 ``_freeze_unrequested_on_demand`` 冻结
            # (置 None 会让同轮别的按需站重组时丢掉它给过的剧照 / 图片地址 / 日期, field_sources 仍指向它而 raw 里没有 Q219).
            if node.site not in on_demand:
                state.fetched[node.cache_key] = None
            state.rescue_reports[node.cache_key] = RescueSiteReport(
                node.site, node.cache_key, RescueStatus.SKIPPED, "nothing_to_fill"
            )
            current().debug("rescue source skipped: nothing to fill", site=node.site, number=query.number)
            continue
        if (
            is_on_demand
            and node.site not in named  # (fork)
            and not (identity_wanted or stale_wanted)
            and not fillable_trigger_fields(on_demand_reasons, allowed[node.site], base_empty)
        ):
            # (fork) 触发原因对应的字段这个按需站补不了 (如只缺简介而 javdb 没有简介): 不发请求 (``on_demand_gate``). 只记报告, 不动 ``state.fetched``:
            # 旧快照留在 usable 与 raw 里, 由 ``_freeze_unrequested_on_demand`` 冻结 (置 None 会让同轮别的按需站重组时丢掉它给过的字段).
            state.rescue_reports[node.cache_key] = RescueSiteReport(
                node.site, node.cache_key, RescueStatus.SKIPPED, TRIGGER_UNFILLABLE
            )
            current().debug("rescue source skipped: trigger unfillable", site=node.site, number=query.number)
            continue
        wanted_by_key[node.cache_key] = frozenset(wanted)
        allowed_by_key[node.cache_key] = allowed[node.site]
        site_reasons = [*on_demand_reasons, *([RescueTrigger.STALE_SNAPSHOT] if stale_wanted else [])]
        trigger_by_key[node.cache_key] = [str(r) for r in (site_reasons if is_on_demand else reasons)]
        asked.append(node)
    # (fork) 第二轮 (``SiteConfig.on_demand_late``, 见 ``on_demand_gate``): 请求 / 等待 / 逐站核对抽成 ``_run_round``, 先跑第一轮,
    # 第二轮的站按第一轮的结果再决定要不要请求.
    late_sites = state.on_demand_late_sites

    async def _run_round(round_nodes: list[FetchNode], round_partial: AggregatedMetadata) -> None:
        # 各站并发取回 (各自仍受主机门限速; 批量刮削时门前排队不会把串行的总时限耗光). 取回阶段整体限时.
        failures: dict[SourceKey, FailureReason] = {}
        clocks = {node.cache_key: QueueClock() for node in round_nodes}
        tasks: dict[SourceKey, asyncio.Task[tuple[FetchNode, MediaMetadata | None]]] = {}
        timed_out: list[SourceKey] = []
        try:
            for node in round_nodes:
                # 任务继承创建时的上下文: 它在共享门前排队的时间记到自己的时间钟里, 不计入下面的取回时限.
                with bind_queue_clock(clocks[node.cache_key]):
                    tasks[node.cache_key] = asyncio.create_task(
                        _fetch_one(
                            node,
                            query,
                            crawlers,
                            snapshots,
                            round_partial,
                            failures=failures,
                            clue_mismatch=state.clue_mismatch,
                            undecided=state.undecided,
                            stale_fallback=state.stale_fallback,
                            frozen=state.frozen_sites,
                            rejudged=state.rejudged_keys,  # (fork)
                            circuit=state.circuit_skipped,
                            skip_reasons=state.skip_reasons,
                            live=True,
                            observations=state.observations,
                            attempts=state.attempts,
                        )
                    )
            pending = {task: key for key, task in tasks.items()}
            loop = asyncio.get_running_loop()
            started = loop.time()
            while pending:
                now = loop.time()
                # 每个站各有自己的截止时刻: 起点 + 时限 + 它已排队的时间 (排队中的站截止时刻随时间后移).
                deadlines = {
                    task: started
                    + live("scraping.rescue_timeout_seconds", RESCUE_TIMEOUT)
                    + min(
                        clocks[key].waited(now), live("scraping.rescue_queue_max_seconds", RESCUE_QUEUE_MAX)
                    )  # (fork) 顺延封顶
                    for task, key in pending.items()
                }
                for task, deadline in deadlines.items():
                    if task.done():
                        continue
                    if deadline <= now:
                        timed_out.append(pending.pop(task))
                        task.cancel()
                if not pending:
                    break
                # 排队中的站截止时刻本来就会后移: 睡眠下限 1 秒, 不因临近的截止时刻空转.
                remaining = [
                    max(deadlines[task] - now, 1.0) if clocks[key].queueing else deadlines[task] - now
                    for task, key in pending.items()
                ]
                done, _ = await asyncio.wait(pending, timeout=min(remaining), return_when=asyncio.FIRST_COMPLETED)
                # 每个站取回就报一次进度 (核对顺序不变), 最长 180 秒 (不含排队) 内也有动静.
                for task in done:
                    pending.pop(task)
                    if on_progress is not None:
                        await on_progress(_resolved_scalar_count(state.result), field_total, "rescue")
        finally:
            # 超时或外层任务被取消 (worker 取消 / 关停): 没完成的取回子任务一律取消并回收, 不留后台请求.
            # 不用 TaskGroup: 某个站的异常 (缓存快照校验失败等) 不能连带取消别的站.
            leftover = [task for task in tasks.values() if not task.done()]
            for task in leftover:
                task.cancel()
            if leftover:
                await asyncio.gather(*leftover, return_exceptions=True)
        if timed_out:
            current().warning(
                "rescue phase timed out, keeping what was fetched",
                number=query.number,
                sites=timed_out,
                limit=live("scraping.rescue_timeout_seconds", RESCUE_TIMEOUT),
                queued={key: round(clocks[key].waited(), 1) for key in timed_out},
            )
        # 身份核对按 rescue_routes 顺序依次做: 前面通过的结果当后面的参照 (语义同串行).
        reassemble: set[SourceKey] = set()
        # 没有可比参照 (主链全落空, 也没有前一轮通过核对的结果): 这一轮取回的结果先攒着, 循环后互相印证.
        no_reference = not _comparable(_rescue_references(graph, state))
        pending_unreferenced: list[tuple[FetchNode, MediaMetadata]] = []
        for node in round_nodes:
            key = node.cache_key
            task = tasks[key]
            is_on_demand = node.site in on_demand
            if task.cancelled():
                # (fork) 排队顺延已到上限算排队超限 (一次请求也没轮到), 否则是取回本身超时
                reason = (
                    "queue_timeout"
                    if clocks[key].waited() >= live("scraping.rescue_queue_max_seconds", RESCUE_QUEUE_MAX)
                    else "fetch_timeout"
                )
                state.rescue_reports[key] = RescueSiteReport(node.site, key, RescueStatus.TIMEOUT, reason)
                _retain_on_demand(state, key, is_on_demand)
                continue
            error = task.exception()
            if key in state.circuit_skipped:
                # 熔断 / 账号停用 / 请求预算 / 逐请求闸门: 没发请求. 不算请求过 (不进 rescue_requested、不做身份核对), 报告记「跳过」和原因.
                # 按需站的旧快照照旧留在聚合里 (冻结), 兜底站没有旧快照可留.
                state.sites_queried.append(key)
                if not is_on_demand:
                    state.fetched[key] = None
                state.rescue_reports[key] = RescueSiteReport(
                    node.site, key, RescueStatus.SKIPPED, state.skip_reasons.get(node.site)
                )
                continue
            state.sites_queried.append(key)
            state.rescue_requested.append(key)
            data = None if error is not None else task.result()[1]
            if error is not None:
                current().warning("rescue source raised", site=node.site, number=query.number, error=repr(error))
            if data is None and node.site in _CACHE_ONLY_SITES.get():
                # (fork) 这个兜底站这次只读快照 (没点名): 库里没有可用快照就当没取到, 不是请求失败.
                if not is_on_demand:
                    state.fetched[key] = None
                state.rescue_reports[key] = RescueSiteReport(node.site, key, RescueStatus.SKIPPED, "cache_only")
                continue
            if data is None:
                # 按需站请求失败: 前两段的旧快照继续参与聚合 (不丢字段), 记成沿用旧快照 (库里照旧保留并打失败标记).
                retained = _retain_on_demand(state, key, is_on_demand)
                if not is_on_demand:
                    state.fetched[key] = None
                elif (
                    not retained
                    and state.fetched.get(key) is not None
                    and (key in state.clue_mismatch or key in state.undecided)
                ):
                    state.fetched[key] = None  # 线索对不上: 旧快照退出聚合, 它给过的字段重新取
                    reassemble.add(key)
                # 存档里没有快照 / 站内查无此片是确定的「没有」, 不是请求出错: 不进 failed.
                missing = failures.get(key) is FailureReason.NOT_FOUND
                if (
                    not missing and not retained and node.site not in state.frozen_sites
                ):  # 沿用旧快照的记 stale_fallback, 不进 failed
                    state.failed.append(key)
                gate_reason = _gate_abort_reason(clocks[key], failures.get(key))
                if gate_reason == "queue_timeout":
                    # 最终失败就是在共享门前排队超过上限 (一次请求也没发出去): 与取回超时区分开.
                    state.rescue_reports[key] = RescueSiteReport(node.site, key, RescueStatus.TIMEOUT, "queue_timeout")
                    continue
                if gate_reason in ("cooldown", BROWSER_PAUSED_DETAIL):
                    state.rescue_reports[key] = RescueSiteReport(node.site, key, RescueStatus.FAILED, gate_reason)
                    continue
                state.rescue_reports[key] = RescueSiteReport(
                    node.site,
                    key,
                    RescueStatus.NOT_FOUND if missing else RescueStatus.FAILED,
                    None if missing else (str(failures[key]) if key in failures else None),
                )
                continue
            state.fetched[key] = data
            if no_reference:
                pending_unreferenced.append((node, data))
                continue
            # 借性别的证据只用前两段与本站自己: 前面兜底站标的性别不算.
            known_male = known_male_keys(
                state.result.actors,
                *(m.actors for k, m in _gender_sources(state).items() if m is not None and k != key),
                data.actors,
            )
            references = _rescue_references(graph, state)
            # 演员维度按演员库认人 (括号别名、别名、实体 id): 先把这个兜底结果与参照名单里的名字查过
            await _load_names_identity(load_actor_identity, state, [data.actors, *(_ref_actors(r) for r in references)])
            with actor_entity_scope(state.actor_identity):
                verdict = judge_rescue(
                    node.site,
                    data,
                    references,
                    known_male,
                    state.witness.file_duration if state.witness is not None else None,
                    _rescue_supporters(graph, state, key),
                )
            if verdict.supported_by:
                current().info(
                    "rescue result kept despite conflict: matches file duration, supported by independent sources",
                    site=node.site,
                    number=query.number,
                    supported_by=list(verdict.supported_by),
                    conflicts_with=list(verdict.conflicts_with),
                )
            if verdict.discounted:
                current().info(
                    "rescue conflict ignored: the conflicting references disagree with most other references",
                    site=node.site,
                    number=query.number,
                    discounted=list(verdict.discounted),
                )
            if verdict.outvoted or verdict.softened or verdict.soft_conflict:
                current().info(
                    "rescue conflicts not counted",
                    site=node.site,
                    number=query.number,
                    accepted=verdict.accepted,
                    **verdict.basis(),
                )
            if not verdict.accepted:
                exclusion = verdict.to_exclusion()
                exclusion.cache_keys.append(key)
                state.excluded[key] = exclusion
                state.rescue_reports[key] = RescueSiteReport(
                    node.site, key, RescueStatus.DISCARDED, str(verdict.reason), basis=verdict.basis()
                )
                if is_on_demand:
                    reassemble.add(key)  # 排除这个站: 它在聚合里给过的字段要重新取
                current().warning(
                    "rescue result discarded",
                    site=node.site,
                    number=query.number,
                    reason=str(verdict.reason),
                    agree=[str(d) for d in verdict.agree],
                    conflict=[str(d) for d in verdict.conflict],
                    references=list(verdict.references),
                )
                continue
            state.rescue_reports[key] = RescueSiteReport(node.site, key, RescueStatus.UNUSED, basis=verdict.basis())
            if verdict.reissue:  # (fork, Q316) 与聚合时的再贩页同一处置: 版次按再版 (商品级字段让位)
                entry = verdict.to_exclusion()
                entry.basis = REISSUE_BASIS
                entry.cache_keys.append(key)
                state.reissue[key] = entry
            # 写的是本片后来的发行日 (再发 / 再上架): 照样采用, 但发售日 / 配信日不取它 (同再贩页)
            no_dates = frozenset({MetadataField.RELEASE}) if verdict.withhold_dates else frozenset()
            state.rescue_candidates.append(
                RescueCandidate(node, data, wanted_by_key[key] - no_dates, allowed_by_key[key] - no_dates)
            )
            if is_on_demand:
                reassemble.add(key)  # 新数据替换旧快照: 来源是这个站的字段要用新数据重新取
            current().info(
                "rescue result passed identity check",
                site=node.site,
                number=query.number,
                agree=[str(d) for d in verdict.agree],
            )
        if pending_unreferenced:
            judged = _judge_without_reference(state, pending_unreferenced, wanted_by_key, allowed_by_key)
            reassemble |= {key for key in judged if key.split(":", 1)[0] in on_demand}
        if reassemble:
            await _reassemble_on_demand(graph, state, reassemble, load_rules, queried, rules)
        for key, why in trigger_by_key.items():
            report = state.rescue_reports.get(key)
            if report is not None and report.status is not RescueStatus.SKIPPED:
                report.triggers = why  # 这个站这次为什么被请求 (被熔断 / 停用 / 预算拦下没请求的不算)
        # 在共享主机门前排队的时间 (不计入取回时限) 记进报告, 方便看出是限速排队还是站点本身慢.
        for key, clock in clocks.items():
            report = state.rescue_reports.get(key)
            if report is not None and (queued := round(clock.waited(), 1)) > 0:
                report.queue_seconds = queued

    early = [node for node in asked if node.site not in late_sites]
    late = [node for node in asked if node.site in late_sites]
    if early and only_costar and state.costar_narrow:
        # (fork) 只因共演缺口触发: 每两个站一批, 两个独立站点组给出一致名单就不再问后面的站 (``costar_gate``)
        for index, batch in enumerate(batches(early)):
            await _run_round(batch, partial if index == 0 else copy.deepcopy(state.result))
            if agreed := _agreed(graph, state):
                state.agreed_cast = [list(names) for names in agreed]
                rest = early[(index + 1) * COSTAR_ASKED_AT_ONCE :]
                for node in [n for n in rest if n.site not in named]:  # (fork)
                    if (
                        node.site not in on_demand
                    ):  # (fork) 按需站不动 state.fetched, 同 ``nothing_to_fill`` 一支 (Q219)
                        state.fetched[node.cache_key] = None
                    state.rescue_reports[node.cache_key] = RescueSiteReport(
                        node.site, node.cache_key, RescueStatus.SKIPPED, COSTAR_AGREED
                    )
                if asked_rest := [n for n in rest if n.site in named]:  # (fork)
                    await _run_round(asked_rest, copy.deepcopy(state.result))
                break
    elif early:
        await _run_round(early, partial)
    if not late:
        return
    # (fork) 第二轮: 触发原因要补的字段, 第一轮已补上 (按需站已重组进结果) 或预判兜底站稍后会补上 (保守口径, 见 ``provisional_rescue_fill``)
    # 就不请求; 身份存疑 / 旧快照复查照常请求.
    provisional = provisional_rescue_fill(state.rescue_candidates)
    now_empty = _rescue_empty_fields(state)
    run_late: list[FetchNode] = []
    for node in late:
        key = node.cache_key
        need = fillable_trigger_fields(on_demand_reasons, allowed[node.site], now_empty) - provisional
        if not need and node.site not in named and not (identity_wanted or node.site in stale_sites):
            state.rescue_reports[key] = RescueSiteReport(node.site, key, RescueStatus.SKIPPED, FILLED_BY_EARLIER)
            current().debug("rescue source skipped: filled by earlier round", site=node.site, number=query.number)
            continue
        cast = {MetadataField.ACTORS} if node.site in named else set()  # (fork) 同第一轮
        wanted_by_key[key] = frozenset(allowed[node.site] & (now_empty | cast))
        run_late.append(node)
    if run_late:
        await _run_round(run_late, copy.deepcopy(state.result))


def _judge_without_reference(
    state: ExecutionState,
    pending: Sequence[tuple[FetchNode, MediaMetadata]],
    wanted_by_key: Mapping[SourceKey, frozenset[MetadataField]],
    allowed_by_key: Mapping[SourceKey, frozenset[MetadataField]],
) -> set[SourceKey]:
    """没有参照时的兜底身份核对 (``rescue.judge_without_reference``): 互相印证通过的进 ``rescue_candidates``, 其余记成身份待审.

    没通过的不写入任何影片字段: 记进 ``state.unverified`` (按需站在字段链上, 靠它挡住取值); 快照留在 ``state.fetched`` (落库时带
    ``_identity`` 存疑标记, 见 ``aggregate`` 尾部), 站级存疑记进 ``state.disputed`` (维度 ``RESCUE_UNVERIFIED_DIMENSION``), 任务结果的
    ``identity_disputes`` 与身份待审据此生成. 前几轮没通过的和这一轮的一起核对, 这次凑够了就撤掉存疑. 返回处理过的节点键.
    """
    pending = [*state.unverified.values(), *pending]
    male = known_male_keys(state.result.actors, *(data.actors for _, data in pending))
    verdicts = judge_without_reference(
        [(node.cache_key, node.site, data) for node, data in pending],
        state.number,
        state.witness.file_duration if state.witness is not None else None,
        male,
    )
    for node, data in pending:
        key = node.cache_key
        verdict = verdicts[key]
        if verdict.accepted:
            earlier = state.disputed.get(node.site) if state.unverified.pop(key, None) is not None else None
            if earlier is not None and earlier.cache_keys == [key]:  # (fork, Q579) 前一轮没通过, 这一轮有佐证了
                del state.disputed[node.site]
            state.rescue_reports[key] = RescueSiteReport(node.site, key, RescueStatus.UNUSED)
            state.rescue_candidates.append(RescueCandidate(node, data, wanted_by_key[key], allowed_by_key[key]))
            current().info(
                "rescue result accepted without reference",
                site=node.site,
                number=state.number,
                basis=verdict.basis,
                supporters=list(verdict.supporters),
                agree=[str(d) for d in verdict.agree],
            )
            continue
        state.unverified[key] = (node, data)
        state.rescue_reports[key] = RescueSiteReport(
            node.site, key, RescueStatus.DISCARDED, str(RescueReason.UNVERIFIED)
        )
        dispute = state.disputed.get(node.site)
        if dispute is None:
            state.disputed[node.site] = SiteExclusion(
                site=node.site,
                main_sites=[],
                conflicts_with=list(verdict.conflicts_with),
                dimensions=[RESCUE_UNVERIFIED_DIMENSION],
                comparisons=dict(verdict.comparisons),
                differences=[
                    {"site": node.site, "field": RESCUE_UNVERIFIED_DIMENSION, "nfo": None, "online": state.number}
                ],
                needs_review=True,
                cache_keys=[key],
            )
        elif key not in dispute.cache_keys:
            dispute.cache_keys.append(key)
        current().warning(
            "rescue result unverified, held for identity review",
            site=node.site,
            number=state.number,
            conflicts_with=list(verdict.conflicts_with),
        )
    return {node.cache_key for node, _ in pending}


def _upgrade_given_cast(state: ExecutionState) -> None:
    """(fork) 名单只有只写名的署名时换成两个独立完整演员表来源一致给出的全名 (``costar_gate.upgrade_given_cast``); 演员字段锁定时不动."""
    if not state.costar_record:
        return
    lists = [(c.key, list(c.data.actors)) for c in state.rescue_candidates if c.node.site in COMPLETE_CAST_SITES]
    upgraded = upgrade_given_cast(state.result.actors, lists, state.actor_identity)
    if upgraded is None:
        return
    actors, keys = upgraded
    before = [item.name for item in state.result.actors]
    state.result.actors = actors
    items = state.result.item_sources.setdefault("actors", {})
    for old, item in zip(before, actors, strict=True):
        if item.name != old:
            items.pop(old, None)
            items[item.name] = keys[0]
            state.actor_sources[item.name] = list(keys)
    current().info(
        "given-name cast replaced by full names",
        number=state.number,
        credits=before,
        names=[item.name for item in actors],
        sources=list(keys),
    )


def _agreed(graph: FetchGraph, state: ExecutionState) -> tuple[list[str], list[str]] | None:
    """(fork) 已请求的兜底站里, 两个独立站点组给出的一致非男名单 (``costar_gate.agreeing_lists``)."""
    lists = [(c.key, list(c.data.actors)) for c in state.rescue_candidates if c.node.site in COMPLETE_CAST_SITES]
    return agreeing_lists(lists, state.result.actors, state.actor_identity)


def _retain_on_demand(state: ExecutionState, key: SourceKey, is_on_demand: bool) -> bool:
    """按需站这次没取到 (请求失败 / 超时): 前两段的旧快照继续参与聚合, 记入 ``stale_fallback`` (库里保留旧快照并打失败标记). 返回是否沿用了旧快照."""
    if not is_on_demand or state.fetched.get(key) is None or key in state.clue_mismatch or key in state.undecided:
        return False  # 新结果与线索对不上: 旧快照也不沿用 (它可能同样是另一部片), 不进 stale_fallback
    state.stale_fallback.add(key)
    return True


async def _reassemble_on_demand(
    graph: FetchGraph,
    state: ExecutionState,
    keys: set[SourceKey],
    load_rules: LoadRules | None,
    queried: set[tuple[FacetKind, str]],
    rules: RulesByKind | None,
) -> None:
    """按需站取回了新数据 (或被排除): 来源是它的字段按现在的数据重新取, 值、``field_sources`` 与 ``raw`` 里的快照保持一致.

    只重取来源是这些站的字段: 别的站给的字段不动 (锁定 / 人工定的值不经引擎, 被字段黑名单与锁定字段减掉的字段本来就不在字段链上).
    被排除的站不在 ``state.usable`` 里, 它给的字段按链上的下一个站重取.
    """
    fresh = AggregatedMetadata(number=state.number)
    result = state.result
    for field in SCALAR_FIELDS:
        if result.field_sources.get(field) in keys:
            setattr(result, field, getattr(fresh, field))
            del result.field_sources[field]
            state.field_notes.pop(str(field), None)
    for key in keys:
        result.external_ids.pop(key, None)
        result.source_urls.pop(key, None)
    rules = await _load_rules(load_rules, graph, state, queried, base=rules)
    _resolve_scalars(graph, state, rules)
    _assemble_aggregate_fields(graph, state)
    for key in keys:
        report = state.rescue_reports.get(key)
        if report is None or report.status is RescueStatus.DISCARDED:
            continue
        report.fields = [str(field) for field, source in result.field_sources.items() if source == key]
        if report.fields:
            report.status = RescueStatus.ACCEPTED
            if key not in state.rescue_accepted:
                state.rescue_accepted.append(key)
    current().info("on-demand sources reassembled", number=state.number, sources=sorted(keys))


ON_DEMAND_NOT_TRIGGERED = "on_demand_not_triggered"
"""按需站这次没触发 (权威来源有结果、关键字段都不缺、身份核对也没存疑): 没请求, 旧快照冻结原样保留."""


def _add_score(state: ExecutionState, key: SourceKey, data: MediaMetadata) -> None:
    if data.score is None or any(item.site == key for item in state.result.scores):
        return
    state.result.scores = [
        *state.result.scores,
        SourcedScore(site=key, score=normalize_score(data.score, data.score_max)),
    ]


def _merge_on_demand_scores(state: ExecutionState) -> None:
    """按需站不在评分字段链上 (链上只有第一、二段的站), 评分要单独并入: 它通过了身份核对的本次结果 (评分人数在快照里, 综合评分按站键取).

    评分不属于「只补空字段」, 所以不看 ``wanted``: 只要这个站这次取回了结果且身份核对通过 (在 ``rescue_candidates`` 里) 就并入.
    """
    for cand in state.rescue_candidates:
        if cand.node.site in state.on_demand_sites:
            # 旧快照的评分已随字段链进了评分表: 这次取回的新评分取代它.
            state.result.scores = [item for item in state.result.scores if item.site != cand.key]
            _add_score(state, cand.key, cand.data)


def _add_archived_mgs_score(state: ExecutionState, snapshots: Mapping[SourceKey, dict]) -> None:
    """(fork) MGStage 现页没给评分时用网页存档旧页的评分 (各站评分加权, 清单 A-27): 存档站只补片长与简介, 评分单独并入.
    本次取回且身份核对通过的优先, 否则用库里没被排除的旧快照."""
    if any(item.site.split(":", 1)[0] in ("mgstage", "wayback_mgstage") for item in state.result.scores):
        return
    for cand in state.rescue_candidates:
        if cand.node.site == "wayback_mgstage":
            _add_score(state, cand.key, cand.data)
            return
    snap = _find_snapshot(snapshots, "wayback_mgstage", None) or _find_snapshot(
        _FROZEN_RAW.get(), "wayback_mgstage", None
    )
    if not isinstance(snap, Mapping) or retry_decision(snap) in ("skip", "refetch"):
        return
    try:
        data = MediaMetadata(**snap)
    except TypeError:
        return
    _add_score(state, "wayback_mgstage", data)


def _add_dmm_trailers_from_rescue(state: ExecutionState, snapshots: Mapping[SourceKey, dict]) -> None:
    """(fork) 别的来源都没给预告时, 用 javtrailers 快照里的 DMM 服务器地址 (缺预告不为此去请求它, 所以只看已有的快照)."""
    if state.result.trailer_urls:
        return
    snap = _find_snapshot(snapshots, "javtrailers", None) or _find_snapshot(_FROZEN_RAW.get(), "javtrailers", None)
    fresh = next((c.data for c in state.rescue_candidates if c.node.site == "javtrailers"), None)
    if fresh is None:
        if not isinstance(snap, Mapping) or retry_decision(snap) in ("skip", "refetch"):
            return
        try:
            fresh = MediaMetadata(**snap)
        except TypeError:
            return
    urls = [url for url in fresh.trailer_urls if (urlsplit(url).hostname or "").endswith(".dmm.co.jp")]
    if urls:
        state.result.trailer_urls = list(dict.fromkeys(urls))
        state.result.item_sources["trailer_urls"] = dict.fromkeys(state.result.trailer_urls, "javtrailers")


def _restore_ambiguous_year_names(state: ExecutionState) -> None:
    """来源给的同名区分年份 (``高瀬りな2020``) 在入口 (``parsing/actor_scrub.py``) 已去掉; 去掉后的名字在演员库里命中多个同名异人时
    单凭名字定不下是谁, 这时恢复带年份的写法留在结果里 (注记 ``actor_year_kept``), 不并进任何一个同名者, 由后续的人工核对处理.
    库里没有同名异人 (没命中或只命中一个) 就保持去掉年份的名字, 并进同名的那一位."""
    for data in state.usable.values():
        if data is None:
            continue
        for original in data.placeholder_values.get("actor_years", []):
            bare = scrub_actor_name(original).names
            if len(bare) != 1 or not state.actor_identity.get(bare[0], ActorEntity()).ambiguous:
                continue
            for item in state.result.actors:
                if item.name == bare[0]:
                    item.name = original
                    sources = state.result.item_sources.get("actors", {})
                    if bare[0] in sources:
                        sources[original] = sources.pop(bare[0])
                    state.field_notes.setdefault("actors", []).append(f"actor_year_kept:{original}")


def _with_placeholder_notes(state: ExecutionState) -> dict[str, list[str]]:
    """``field_notes`` 加上「来源给了占位值被滤掉」注记 ``placeholder:<来源>:<原文>`` (按字段归入 actors / directors / series ...; 原文在快照的 ``placeholder_values``)."""
    notes = {k: list(v) for k, v in state.field_notes.items()}
    for key, data in state.usable.items():
        if data is None:
            continue
        for field_name, names in data.placeholder_values.items():
            notes.setdefault(field_name, []).extend(f"placeholder:{key}:{name}" for name in names)
    return notes


def _freeze_unrequested_on_demand(state: ExecutionState, snapshots: Mapping[SourceKey, dict]) -> None:
    """本次没请求的按需站: 库里的旧快照冻结 (``frozen_sites``: 不打 ``_stale``、不记失败), 第二层逐站结论记 ``skipped``;
    旧快照的评分并入评分表 (跟「没发请求的站」同口径参与聚合, 否则综合评分会随触发与否来回变). 被排除 / 身份待审的旧快照不算.
    """
    requested = {key.split(":", 1)[0] for key in state.rescue_requested}
    for site in sorted(state.on_demand_sites - requested):
        state.frozen_sites.add(site)
        state.skip_reasons.setdefault(site, ON_DEMAND_NOT_TRIGGERED)
        state.rescue_reports.setdefault(
            site, RescueSiteReport(site, site, RescueStatus.SKIPPED, ON_DEMAND_NOT_TRIGGERED)
        )
        snap = _find_snapshot(snapshots, site, None) or _find_snapshot(_FROZEN_RAW.get(), site, None)
        if not isinstance(snap, Mapping) or retry_decision(snap) in ("skip", "refetch"):
            continue
        try:
            data = MediaMetadata(**snap)
        except TypeError:
            continue
        _add_score(state, site, data)


def _rescue_keys(state: ExecutionState) -> set[SourceKey]:
    """本次请求过的真正兜底来源 (按需站是主来源, 不算)."""
    return {key for key in state.rescue_requested if key.split(":", 1)[0] not in state.on_demand_sites}


def _gate_abort_reason(clock: QueueClock, failure: FailureReason | None) -> str | None:
    """最终失败确实出在共享门上 (排队超限 / 限速冷却) 时给出原因; 门放弃过、但后来请求成功或别的原因失败时不算."""
    expected = {
        "queue_timeout": FailureReason.TIMEOUT,
        "cooldown": FailureReason.RATE_LIMITED,
        BROWSER_PAUSED_DETAIL: FailureReason.CLOUDFLARE_CHALLENGE,
    }.get(clock.abort or "")
    return clock.abort if expected is not None and failure is expected else None


def _front_sources(graph: FetchGraph, state: ExecutionState) -> list[tuple[SourceKey, list[FilmActor]]]:
    """前两段里给了演员名单的来源, 按路由顺序: 只用演员字段链上的节点 (``field_blacklist[actors]`` 排除的站不在链上, 不投票); 兜底来源不在内."""
    rescue = _rescue_keys(state)
    usable = state.usable
    found = [
        (node.cache_key, list(data.actors))
        for node in graph.field_chains[MetadataField.ACTORS]
        if node.cache_key not in rescue and (data := usable.get(node.cache_key)) is not None and data.actors
    ]
    # (fork, Q364) 网上有名单时旧 NFO 的不算共演佐证或缺口
    return [(k, a) for k, a in found if k.split(":", 1)[0] not in NON_INDEPENDENT_SITES] or found


def _costar_gap(graph: FetchGraph, state: ExecutionState, *, cached_full_cast: bool = False) -> bool:
    """名单可能漏人, 值得请第三段核实: 前两段有来源列了不在最终名单里的非男共演 (``find_extra_costars``),
    或名单只有一个独立来源 (站点组, 旧 NFO 不算) 撑着 (``ACTOR_MIN_INDEPENDENT_SOURCES`` 个都不到, 没有第二个来源能对出漏的人),
    (fork) 或名单里有人只有一组支持、又没有官方名单 (``costar_gate.weakly_supported``)."""
    front = _front_sources(graph, state)
    if state.costar_narrow and official_cast_settled(front, state.result.actors, state.actor_identity):  # (fork)
        # 第三段有齐全演员表的站已有缓存快照时不受收窄限制 (缓存优先, 不联网; 见 ``costar_gate``)
        return cached_full_cast
    groups = {site_group(key) for key, _ in front if key.split(":", 1)[0] not in NON_INDEPENDENT_SITES}
    if len(groups) < ACTOR_MIN_INDEPENDENT_SOURCES:
        return True
    if weakly_supported(front, state.result.actors, state.actor_identity):  # (fork) 有人只有一组支持且没有官方名单
        return True
    # (fork) 主合并后按官方名单转了待审的人不算缺口: 补不补已由官方名单定了, 不为他们请求第三段
    ignore = [*state.suppressed_costars, *state.official_held]
    return bool(find_extra_costars(state.result.actors, front, state.actor_identity, ignore))


def _stored_cast_sources(
    snapshots: Mapping[SourceKey, dict], sites: Iterable[str]
) -> list[tuple[SourceKey, list[FilmActor]]]:
    """(fork) 第三段有齐全演员表的站在库里留着的快照给的名单. 判成另一部片 / 身份未定 / 同号分不清的 (``retry_decision`` 为 refetch / skip) 不算;
    上次没查 / 请求失败留下的 ``_stale`` 快照照常算. 只用来判断要不要为共演缺口请求这些站 (``_stored_costar_gap``), 不当名单证据."""
    found: list[tuple[SourceKey, list[FilmActor]]] = []
    for site in sites:
        key = next((k for k in (site, *(f"{site}:{lang}" for lang in Language)) if k in snapshots), None)
        snap = snapshots.get(key) if key is not None else None
        if snap is not None and _REJUDGE_MARKS.get() and _legacy_rejudgeable(snap):
            # (fork) 旧格式标记这次会重判掉: 按没标记看, 否则重算两次的触发条件不一样
            snap = {k: v for k, v in snap.items() if k != IDENTITY_MARK}
        if key is None or not isinstance(snap, Mapping) or retry_decision(snap) in ("skip", "refetch"):
            continue
        try:
            meta = _normalize_source_text(MediaMetadata(**snap), site)
        except TypeError:
            continue
        if meta.actors:
            found.append((key, list(meta.actors)))
    return found


def _stored_costar_gap(
    graph: FetchGraph, state: ExecutionState, stored: Sequence[tuple[SourceKey, list[FilmActor]]]
) -> bool:
    """(fork) 前两段对出的名单没有缺口, 但第三段站点库里的快照列了名单外的非男共演: 也算缺口, 请这些站按现行规则核一次.
    第三段只在缺口出现时才请求, 不这样看库里快照, 前两段一致漏掉的人永远补不回来 (快照留在库里、标着没查)."""
    if not stored:
        return False
    keys = {key for key, _ in stored}
    ignore = [*state.suppressed_costars, *state.official_held]
    extras = find_extra_costars(
        state.result.actors,
        [*_front_sources(graph, state), *stored],
        state.actor_identity,
        ignore,
        include_renamed=True,  # 配成改名的也要核: 兜底来源列了的转待审 (``CostarReason.POSSIBLE_RENAME``)
    )
    return any(key in keys for extra in extras for key in extra.sources)


async def _with_reference_works(
    lookup: ReferenceWorksLookup,
    wanted: Mapping[str, Collection[int]],
    verdicts: Mapping[str, tuple[str, frozenset[str]]],
) -> dict[str, tuple[str, frozenset[str]]]:
    """(fork, Q563) 参考站该演员作品表取得到时, 「别的来源也署她」按作品表判; 取不到的保留库内数据的近似 (别的片的独立来源名单)."""
    out = dict(verdicts)
    for name, ids in wanted.items():
        try:
            works = await lookup.reference_works(name)
        except Exception as error:
            current().warning("reference works lookup failed", actor=name, error=str(error))
            works = None
        if works is None:
            current().info("reference-only cast judged on library data", actor=name)
            continue
        verdict, sites = out.get(name, (CostarIdentity.UNKNOWN.value, frozenset()))
        sites = sites - {INDEPENDENT_WORKS}
        if works.independent:
            sites = sites | {INDEPENDENT_WORKS}
            if not ids and str(verdict) == CostarIdentity.UNKNOWN.value:  # 库里没有她: 作品表证实确有其人
                verdict = CostarIdentity.PROFILED.value
        current().info(
            "reference-only cast judged on reference works",
            actor=name,
            works=len(works.numbers),
            independent=list(works.independent),
        )
        out[name] = (verdict, sites)
    return out


async def _hold_unbacked_references(
    state: ExecutionState,
    sources: Sequence[tuple[str, Sequence[FilmActor]]],
    check_costar_identity: CheckCostarIdentity | None,
) -> list[str]:
    """(fork) 名单上只有参考站列了、完整演员表都没有的人 (``reference_cast``) 从名单上拿掉、转待审 ``reference_only``, 返回这些名字 (不再当补入候选).
    名单只靠参考站一个站点组时第三段总会触发 (``_costar_gap``), 所以只在共演补充里查."""
    names = unbacked_reference_names(
        state.result.actors,
        sources,
        state.actor_identity,
        approved=state.approved_costars,
        stated=_stated_headcount(state),
    )
    matcher = costar_matcher(state.actor_identity, _costar_lists(state, sources))
    # (fork, Q563) 演员库确认真实、她别的作品别的来源也署她的, 按 ``judge_costar`` 判得出能补的留在名单上, 不再一律转待审
    if names and check_costar_identity is not None:
        wanted = {name: frozenset(entity.ids if (entity := state.actor_identity.get(name)) else ()) for name in names}
        try:
            verdicts = await check_costar_identity(wanted)
        except Exception as error:
            current().warning("reference-only cast check failed, holding them", error=str(error))
            verdicts = {}
        if isinstance(check_costar_identity, ReferenceWorksLookup):
            verdicts = await _with_reference_works(check_costar_identity, wanted, verdicts)
        names = [
            item.name
            for item in state.result.actors
            if item.name in names
            and (
                judge_costar(
                    _listed_extra(item, sources, matcher.same),
                    _strongest_identity({str(verdicts.get(item.name, (CostarIdentity.UNKNOWN,))[0])}),
                    confirmed_by=verdicts.get(item.name, ("", frozenset()))[1],
                    ts_signal=_costar_protected(state, _listed_extra(item, sources, matcher.same), film=False),
                    ts_film=is_trans_film(_costar_texts(state)),
                    off_era=off_era(state.actor_identity.get(item.name), state.result.release),
                )[0]
                is not CostarStatus.ADOPTED
            )
        ]
    if not names:
        return []
    gone = [item for item in state.result.actors if item.name in names]
    _drop_listed(state, names)
    state.costars.extend(
        costar_entry(_listed_extra(item, sources, matcher.same), CostarStatus.PENDING, CostarReason.REFERENCE_ONLY)
        for item in gone
        if not any(matcher.same(item.name, name) for name in state.suppressed_costars)  # 用户撤回过的不再进待审
    )
    current().info("costar held: listed only by a reference site", number=state.number, names=names)
    return names


def _costar_lists(
    state: ExecutionState, sources: Sequence[tuple[SourceKey, Sequence[FilmActor]]]
) -> list[Sequence[FilmActor]]:
    """共演比对用的各份名单: 当前名单与各来源 (旧 NFO 不算, 与 ``find_extra_costars`` 一致)."""
    return _costar_lists_of(state.result.actors, sources)


def _approved_missing(graph: FetchGraph, state: ExecutionState) -> bool:
    """用户采纳过的共演里, 还有人不在目前的名单里 (重刮时要把他找回来). 同一人按共演口径比 (繁简、括号别名、演员库实体)."""
    matcher = costar_matcher(state.actor_identity, _costar_lists(state, _front_sources(graph, state)))
    return any(
        not any(matcher.same(item.name, name) for item in state.result.actors) for name in state.approved_costars
    )


def _drop_unbacked_simplified_names(state: ExecutionState, cands: Sequence[RescueCandidate]) -> None:
    """主合并里只靠 javlibrary 留下的简体写法 (``single_source:名字`` 警告, 见 ``merge_actor_lists``): 兜底来源给了名单 (不是只有它自己),
    就去掉它 (旧名的简体写法, 不能当新的演员名); 兜底来源列的现名由共演补入流程按规则补. 兜底来源也没有名单则留下待核."""
    if not any(c.data.actors for c in cands):
        return
    marks = {w.split(":", 1)[1] for w in state.actor_merge_warnings if w.startswith(f"{SIMPLIFIED_SINGLE_WARNING}:")}
    gone = {a.name for a in state.result.actors if a.name in marks}
    if not gone or all(a.name in gone for a in state.result.actors):
        return
    state.result.actors = [a for a in state.result.actors if a.name not in gone]
    state.primary_actors = [n for n in state.primary_actors if n not in gone]
    for name in gone:
        state.result.item_sources.get("actors", {}).pop(name, None)
        state.actor_sources.pop(name, None)
    state.actor_merge_warnings = [
        f"{SIMPLIFIED_NAME_WARNING}:{w.split(':', 1)[1]}" if w.split(":", 1)[-1] in gone else w
        for w in state.actor_merge_warnings
    ]
    current().info("dropped javlibrary simplified actor names", number=state.number, names=sorted(gone))


def _web_snapshots(state: ExecutionState) -> list[MediaMetadata]:
    """共演保护判断取的网上来源快照: 旧 NFO (``local_nfo``) 的标签 / 标题 / 演员标记不是证据, 与待审重审同一口径."""
    return [
        data
        for key, data in state.usable.items()
        if data is not None and key.split(":", 1)[0] != str(SiteName.LOCAL_NFO)
    ]


def _costar_texts(state: ExecutionState) -> list[str]:
    snapshots = _web_snapshots(state)
    return [*(tag for data in snapshots for tag in data.tags), *(d.title or "" for d in snapshots)]


def _costar_protected(state: ExecutionState, extra: ExtraCostar, *, film: bool = True) -> bool:
    """(fork) 共演候选是不是受保护: 与待审重审共用 ``actor_merge.costar_is_protected`` (取全部快照的演员标记、标签与标题).

    ``film`` 为假时只看个人级信号 (名字标记 / 来源演员标记 / 演员库变性者标记), 不看「本片是变性题材」. 旧 NFO 的快照不算."""
    snapshots = _web_snapshots(state)
    return costar_is_protected(
        {extra.actor.name, *extra.written.values()},
        state.actor_identity,
        marks=[m for data in snapshots for m in data.placeholder_values.get("actor_marks", [])],
        texts=_costar_texts(state) if film else [],
    )


def _collapse_merged_duplicates(
    merged: ActorMerge, sources: Sequence[tuple[str, Sequence[FilmActor]]], identity: Mapping[str, ActorEntity]
) -> None:
    """名单里同一人的两种写法同时在时只留一个 (``collapse_short_duplicates``), 主选名单与补入来源跟着改."""
    actors, collapsed = collapse_short_duplicates(merged.actors, sources, identity)
    if not collapsed:
        return
    merged.actors = actors
    by_name = {item.name: item for item in actors}
    primary: list[FilmActor] = []
    for item in merged.primary_actors:
        kept = by_name.get(collapsed.get(item.name, item.name), item)
        if all(other.name != kept.name for other in primary):
            primary.append(kept)
    merged.primary_actors = primary
    for short, full in collapsed.items():
        keys = merged.added_by.pop(short, None)
        if keys and full in merged.added_by:
            merged.added_by[full] = list(dict.fromkeys([*merged.added_by[full], *keys]))
        merged.warnings.append(f"{SHORT_DUPLICATE_WARNING}:{short}:{full}")


def _identity_of(extra: ExtraCostar, verdicts: Mapping[str, tuple[str, frozenset[str]]]) -> CostarIdentity | None:
    """候选共演名字的身份核对里是否有「确认存在」: 有返回 ``CONFIRMED``, 否则 ``None`` (只关心要不要保护)."""
    found = {str(verdicts.get(n, (CostarIdentity.UNKNOWN, frozenset()))[0]) for n in extra.written.values()}
    return CostarIdentity.CONFIRMED if str(CostarIdentity.CONFIRMED) in found else None


def _adds_no_person(extra: ExtraCostar, state: ExecutionState) -> bool:
    """补入后换成的展示名已经在名单里 (同一人的另一种写法): 不新增一个人, 也就谈不上「多出来」.

    (fork) 演员库里他的写法与名单里某人命中同一个实体 (各自只命中一个、不是同名多人) 也算: 落库按实体挂人, 写进去不会多一个人.
    共演比对 (``costar_matcher``) 不把同一份名单里的两个写法连成一人 (javbus 有时把同一人的两种写法都列上), 所以要在这里另看实体."""
    shown = settle_display_names([extra.actor], state.actor_identity)[0].name
    if any(match_key(item.name) == match_key(shown) for item in state.result.actors):
        return True
    mine = _sole_entities([extra.actor.name, *extra.written.values()], state.actor_identity)
    return bool(mine) and any(_sole_entities([item.name], state.actor_identity) & mine for item in state.result.actors)


def _same_seat_extras(
    state: ExecutionState,
    stated: int | None,
    sources: Sequence[tuple[SourceKey, Sequence[FilmActor]]],
    judged: Sequence[tuple[ExtraCostar, CostarStatus, CostarReason | None, Seat | None]],
    verdicts: Sequence[SeatVerdict],
    same: Callable[[str, str], bool],
) -> set[int]:
    """(fork) 本批要补入的单一来源候选里可能同一座位的 (``single_source.contested_seats``), 返回在 ``judged`` 里的下标.
    只看除了这份名单外没有别的依据的人: 演员库认得 (有资料 / 作品)、演员页作品列表有本片、片名写了她、用户采纳过的另有依据, 不在其内."""
    kept = [
        (index, extra, reason, seat)
        for index, ((extra, status, reason, seat), verdict) in enumerate(zip(judged, verdicts, strict=True))
        if status is CostarStatus.ADOPTED and verdict is SeatVerdict.KEEP and not (seat and seat.same_person)
    ]
    unsure = [
        (index, extra)
        for index, extra, reason, _ in kept
        if len(extra.groups) < MIN_COSTAR_GROUPS
        and reason in (CostarReason.SINGLE_SOURCE_NO_CONFLICT, CostarReason.WIKI_LISTED)
    ]
    if len(unsure) < 2:
        return set()
    lists = [non_male_actors(actors) for key, actors in sources if key.split(":", 1)[0] not in NON_INDEPENDENT_SITES]
    identity = state.actor_identity
    heads = _head_count([*non_male_actors(state.result.actors), *(extra.actor for _, extra, _, _ in kept)], identity)
    found = contested_seats(
        [([extra.actor.name, *extra.written.values()], extra.groups) for _, extra in unsure],
        [[a.name for a in actors] for actors in lists],
        heads,
        stated if stated is not None else max((_head_count(actors, identity) for actors in lists), default=0),
        same,
    )
    return {unsure[i][0] for i in found}


def _head_count(actors: Sequence[FilmActor], identity: Mapping[str, ActorEntity]) -> int:
    """(fork) 名单人数: 演员库里命中同一个实体的几种写法算一人 (落库按实体挂人)."""
    seen: set[int] = set()
    count = 0
    for item in actors:
        ids = _sole_entities([item.name], identity)
        if ids & seen:
            continue
        seen |= ids
        count += 1
    return count


def _sole_entities(names: Iterable[str], identity: Mapping[str, ActorEntity]) -> frozenset[int]:
    """(fork) 这些写法在演员库里各自唯一命中的实体 id (没命中 / 同名多人的不算)."""
    return frozenset(
        i for name in names if (entity := identity.get(name)) is not None and not entity.ambiguous for i in entity.ids
    )


def _seat_kind(status: CostarStatus, reason: CostarReason | None) -> SeatKind:
    """(fork) 共演候选按现行规则的判定在人数核对里算哪一类 (``cast_count.SeatKind``)."""
    if status is not CostarStatus.ADOPTED:
        return SeatKind.PENDING
    if reason is CostarReason.IDENTITY_CONFIRMED:
        return SeatKind.CONFIRMED
    if reason in SINGLE_SOURCE_ADOPTIONS:
        return SeatKind.LOOSE
    return SeatKind.FIRM


def _drop_listed(state: ExecutionState, names: Collection[str]) -> None:
    """(fork) 从名单上拿掉这些人 (转待审): 主选名单、补入来源与逐人来源一起改."""
    state.result.actors = [item for item in state.result.actors if item.name not in names]
    state.primary_actors = [name for name in state.primary_actors if name not in names]
    for name in names:
        state.result.item_sources.get("actors", {}).pop(name, None)
        state.actor_sources.pop(name, None)


def _log_headcount_mismatch(state: ExecutionState, stated: int | None, adopted: Sequence[str]) -> None:
    """(fork) 片名写了人数、补完之后名单人数仍对不上 (多站名单本来就多 / 身份确认的人让人数超过或仍不够): 不留沉默分支, 方便事后按番号找出来复核."""
    if stated is None:
        return
    final = _head_count([item for item in state.result.actors if item.gender != ActorGender.MALE], state.actor_identity)
    if count_matches(stated, non_male=final, total=_head_count(state.result.actors, state.actor_identity)):
        return
    current().info(
        "costar headcount mismatch kept", number=state.number, stated=stated, final=final, adopted=list(adopted)
    )


def _strongest_identity(found: Collection[str]) -> CostarIdentity:
    """一个人各种写法的身份核对结果合成一个: 确认 > 存疑 > 有作品的实体 > 有资料 > 查不到."""
    for identity in (
        CostarIdentity.CONFIRMED,
        CostarIdentity.SUSPECT,
        CostarIdentity.ESTABLISHED,
        CostarIdentity.PROFILED,
    ):
        if str(identity) in found:
            return identity
    return CostarIdentity.UNKNOWN


async def _screen_single_source_cast(
    state: ExecutionState,
    adopted: Sequence[tuple[FilmActor, tuple[SourceKey, ...]]],
    check_costar_identity: CheckCostarIdentity | None,
) -> list[tuple[FilmActor, tuple[SourceKey, ...]]]:
    """(fork) 整份靠兜底补的名单里只有一个站点组给出的人 (清单 R-01 / B-25, 用户 12-27): 走到这里时现有兜底链已查过、没有别的来源,
    没有冲突就写入并记依据; 有冲突 (片名人数超了 / 名字是几个人重名 / 演员库身份核对不通过或拆分过 / 变性信号 / 只有参考站) 记待审,
    原因码写明是哪一种 (判定与共演补充同一套: ``judge_costar`` / ``cast_count.headcount_verdicts``). 别的来源给了不同的名单由
    ``rescue.consensus_actors`` 处理. 身份核对跑不了时查不了冲突, 全部待审. 两个以上站点组给出的人照旧.
    不记共演 (``costar_record`` 为假) 或调用方没给身份核对时不判."""
    single = {item.name for item, keys in adopted if len({site_group(key) for key in keys}) < MIN_COSTAR_GROUPS}
    if not single or not state.costar_record or check_costar_identity is None:
        return list(adopted)
    wanted = {
        item.name: frozenset(entity.ids if (entity := state.actor_identity.get(item.name)) else ())
        for item, _ in adopted
        if item.name in single
    }
    checked = True
    try:
        verdicts = await check_costar_identity(wanted)
    except Exception as error:
        checked = False
        current().warning("cast identity check failed, single-source names held", error=str(error))
        verdicts = {}
    matcher = _Matcher(state.actor_identity)
    names = [item.name for item, _ in adopted]
    by_source: dict[SourceKey, list[str]] = {}
    for item, keys in adopted:
        for key in keys:
            by_source.setdefault(key, []).append(item.name)
    judged: list[tuple[FilmActor, tuple[SourceKey, ...], ExtraCostar, CostarStatus, CostarReason | None]] = []
    for item, keys in adopted:
        entity = state.actor_identity.get(item.name)
        extra = ExtraCostar(
            actor=item.model_copy(),
            written=dict.fromkeys(keys, item.name),
            groups=tuple(dict.fromkeys(site_group(key) for key in keys)),
            ambiguous=bool(entity and entity.ambiguous),
        )
        if item.name not in single:
            judged.append((item, keys, extra, CostarStatus.ADOPTED, None))
            continue
        if any(matcher.same(item.name, name) for name in state.suppressed_costars):
            continue  # 用户撤回过的不再补
        verdict, sites = verdicts.get(item.name, (CostarIdentity.UNKNOWN, frozenset()))
        approved = any(matcher.same(item.name, name) for name in state.approved_costars)
        if str(verdict) == str(CostarIdentity.MALE):
            if _costar_protected(state, extra):
                judged.append((item, keys, extra, CostarStatus.PENDING, CostarReason.MALE_PROTECTED))
            continue
        status, reason = judge_costar(
            extra,
            _strongest_identity({str(verdict)}),
            approved=approved,
            confirmed_by=sites,
            ts_signal=_costar_protected(state, extra, film=False),
            ts_film=is_trans_film(_costar_texts(state)),
            empty_cast=checked,
            doubt=single_source_doubt(item.name, names, list(by_source.values()), state.actor_identity, matcher.same),
            off_era=off_era(entity, state.result.release)
            and not _holds_split_seat(state, item.name, by_source.values()),  # (fork)
        )
        judged.append((item, keys, extra, status, reason))
    counts = headcount_verdicts(
        _stated_headcount(state),
        [
            Seat(_seat_kind(status, reason), approved=reason is CostarReason.APPROVED)
            if item.name in single
            else Seat(SeatKind.FIRM)
            for item, _, _, status, reason in judged
        ],
        official_complete=False,
    )
    out: list[tuple[FilmActor, tuple[SourceKey, ...]]] = []
    for (item, keys, extra, status, reason), count in zip(judged, counts, strict=True):
        if count is not SeatVerdict.KEEP:
            status, reason = CostarStatus.PENDING, CostarReason(count.value)
        if item.name in single:
            state.costars.append(costar_entry(extra, status, reason))
        if status is CostarStatus.ADOPTED:
            out.append((item, keys))
    return out


async def _supplement_costars(
    graph: FetchGraph,
    state: ExecutionState,
    load_actor_identity: LoadActorIdentity | None,
    check_costar_identity: CheckCostarIdentity | None,
) -> None:
    """名单不空时补漏掉的共演: 只在因共演缺口触发时才跑. 前两段有两个以上站点组都列了的人归主合并管, 这里不重判; 只有一个站点组列了的人记待审 (除非演员页作品列表证实), 兜底来源没请求到 (没配置 / 都跳过 / 都没结果) 也照样记, 不让他们无声消失.

    候选 = 前两段 (演员字段链上的来源) 与通过身份核对的兜底来源里「真多出来」的非男共演 (``find_extra_costars``: 改名 / 别名配对、
    繁简、括号别名、演员库实体都算同一人). 独立来源数 = 站点组数. 判定见 ``rescue.judge_costar``: 至少两个站点组都列了、至少一个是兜底来源、
    名字在演员库里不是同名多人、站点结果身份核对 (Q108) 没判 suspect 的补进名单; 只有一个站点组的、身份定不下的不补, 记 ``state.costars`` 待审;
    用户采纳过的直接补. 都不改各来源快照 (第一层). 名单是空的 (整份靠兜底补) 由 ``_adopt_rescue`` 按多数补; (fork) 至少两份名单补上的, 只有一份名单列了的人再在这里判 (``rescue_leftovers``).
    """
    if (
        not state.costar_record
        or not has_non_male_actor(state.result)
        or (str(MetadataField.ACTORS) in state.rescue_field_sources and not state.rescue_leftovers)  # (fork)
    ):
        return
    if not state.costar_triggered:
        # 设置关闭 (不请求兜底站) 时没有第三段触发它: 这里自己看缺口, 只记待审; 设置开着则只认第三段的触发.
        if state.costar_supplement or not _costar_gap(graph, state):
            return
        state.costar_triggered = True
    approved_names = state.approved_costars if state.costar_supplement else ()
    cands = [c for c in state.rescue_candidates if MetadataField.ACTORS in c.wanted]
    by_key = {c.key: c for c in cands}
    _drop_unbacked_simplified_names(state, cands)
    sources = [*_front_sources(graph, state), *((c.key, list(c.data.actors)) for c in cands)]
    await _load_names_identity(load_actor_identity, state, [state.result.actors, *(actors for _, actors in sources)])
    # 第三段来源补齐后才凑得出两个独立站点组的单站写法换人 (主合并只有前两段来源时做不了): 换上已知实体, 被换掉的名字记待审
    swapped, replaced, support = replace_single_site_in_list(state.result.actors, sources, state.actor_identity)
    if replaced or [a.name for a in swapped] != [a.name for a in state.result.actors]:
        # 换人 (记待审) 与短名换成全名写法 (同一人的另一种写法, 不记待审) 都在这里落到名单上
        before = {a.name for a in state.result.actors}
        state.result.actors = swapped
        for name in sorted(support):
            if name not in before:
                state.actor_sources.setdefault(name, []).extend(sorted(support[name]))
        state.replaced_costars.extend(_replaced_costar_entry(item) for item in replaced)
        state.primary_actors = [n for n in state.primary_actors if n not in before - {a.name for a in swapped}]
    references = await _hold_unbacked_references(state, sources, check_costar_identity)
    # (fork) 主合并后已按官方名单转了待审的人 (``state.official_held``) 与刚转待审的人不再当候选: 待审行已记, 补不补已由官方名单 / 完整演员表定了
    extras = find_extra_costars(
        state.result.actors,
        sources,
        state.actor_identity,
        [*state.suppressed_costars, *state.official_held, *references],
        include_renamed=True,  # (fork) 配成改名的人兜底来源列了时转待审, 不无声丢掉
    )
    # 「是不是用户采纳过的那个人」「在不在名单里」与找候选用同一套口径 (繁简、括号别名、演员库实体).
    matcher = costar_matcher(state.actor_identity, _costar_lists(state, sources))
    verdicts: Mapping[str, tuple[str, frozenset[str]]] = {}
    if extras and check_costar_identity is not None:
        wanted: dict[str, frozenset[int]] = {}
        for extra in extras:
            for name in extra.written.values():
                ids = {i for piece in matcher.pieces(name) if (e := state.actor_identity.get(piece)) for i in e.ids}
                wanted[name] = frozenset(ids)  # 身份已在聚合里查过一次, 这里直接用, 不再按名字查演员库
        try:
            verdicts = await check_costar_identity(wanted)
        except Exception as error:
            current().warning("costar identity check failed, continuing without it", error=str(error))
    adopted: list[tuple[FilmActor, tuple[SourceKey, ...]]] = []
    # (fork) 先逐个按现行规则判 (``judge_costar``), 片名人数核对要等整批判完 (同批别的补入也算进名单人数), 之后按候选原来的顺序落名单
    judged: list[tuple[ExtraCostar, CostarStatus, CostarReason | None, Seat | None]] = []
    stated = _stated_headcount(state)  # (fork) 片名里的出演人数
    official = _complete_official_lists(stated, sources)  # (fork) 非男人数与片名一致的官方名单 (完整的出演名单)
    # (fork) 单一来源的人怎么判 (清单 B-23): 有没有官方名单, 各来源名单 (认两个人并列写出), 同番号另一部片写的人
    lists = [(key, [a.name for a in non_male_actors(actors)]) for key, actors in sources]
    lists = [(key, names) for key, names in lists if key.split(":", 1)[0] not in NON_INDEPENDENT_SITES]
    listed = [a.name for a in non_male_actors(state.result.actors)]
    official_names = official_names_by_source(lists, OFFICIAL_ACTOR_SITES)
    official_listed = has_official_list(official_names, listed, matcher.same)
    titles = [data.title for data in _web_snapshots(state) if data.title]
    excluded_sites = {key.split(":", 1)[0] for key in state.excluded}
    other_cast = [n for names, _ in _excluded_cast(state, state.snapshots, excluded_sites) for n in names]
    for extra in extras:
        approved = any(matcher.same(extra.actor.name, name) for name in approved_names)
        via_rescue = any(key in by_key for key in extra.sources)
        if not via_rescue and not approved and len(extra.groups) >= MIN_COSTAR_GROUPS:
            continue  # 前两段自己够票却没补上: 主合并有它的理由 (改名 / 小超集等), 这里不重判, 也不记待审
        results = [verdicts.get(n, (CostarIdentity.UNKNOWN, frozenset())) for n in extra.written.values()]
        found = {str(verdict) for verdict, _ in results}
        if str(CostarIdentity.MALE) in found:  # (fork) 别的影片里有男优证据: 男优不收, 也不记待审
            if not _costar_protected(state, extra):
                current().info("costar dropped as male actor", number=state.number, name=extra.actor.name)
                continue
            # 受保护 (变性者标记 / 名字带 [TS] / 变性题材片): 不删, 转待审, 不自动补进名单 (不进人数核对)
            judged.append((extra, CostarStatus.PENDING, CostarReason.MALE_PROTECTED, None))
            continue
        if extra.renamed_from and not approved:
            # (fork) 每组里都与名单上没对上的人一一对应 (被当成改名): 兜底来源列了的转待审, 不补也不进人数核对; 只有前两段列了的照旧不记
            if via_rescue:
                judged.append((extra, CostarStatus.PENDING, CostarReason.POSSIBLE_RENAME, None))
            continue
        identity = _strongest_identity(found)
        confirmed_by = {site for verdict, sites in results if verdict == CostarIdentity.CONFIRMED for site in sites}
        # (fork, Q563) 「她的作品别的来源也署她」的记号不是确认站, 单独带过去
        confirmed_by |= {site for _, sites in results for site in sites if site == INDEPENDENT_WORKS}
        if identity is CostarIdentity.CONFIRMED and any(matcher.same(extra.actor.name, n) for n in other_cast):
            # (fork) 她也在同番号另一部片的名单里: 作品表只记番号, 证明不了列的是本片
            identity, confirmed_by = CostarIdentity.UNKNOWN, set()
        doubt = single_source_doubt(
            extra.actor.name, listed, [names for _, names in lists], state.actor_identity, matcher.same
        )
        written = [extra.actor.name, *extra.written.values()]
        backing = other_evidence(written, listed, lists, official_names, titles, matcher.same)
        status, reason = judge_costar(
            extra,
            identity,
            approved=approved,
            confirmed_by=confirmed_by,
            ts_signal=_costar_protected(state, extra, film=False),
            ts_film=is_trans_film(_costar_texts(state)),
            official_listed=official_listed,
            # 有官方名单时名字上的疑点只挡库里查不到、凭片名 / 素人百科补的人
            doubt=doubt if not official_listed or identity is CostarIdentity.UNKNOWN else None,
            off_era=off_era(state.actor_identity.get(extra.actor.name), state.result.release)
            and not _holds_split_seat(state, extra.actor.name, [names for _, names in lists]),  # (fork)
            backing=backing,
        )
        seat = Seat(
            _seat_kind(status, reason),
            official=any(matcher.same(extra.actor.name, other.name) for names in official for other in names),
            approved=approved,
            same_person=_adds_no_person(extra, state),
        )
        judged.append((extra, status, reason, seat))
    # (fork) 片名人数核对 (``cast_count.headcount_verdicts``, 用户 12-20): 名单上的人与候选一起判. 官方名单完整时官方没列的都转待审
    # (名单上的也一样, 主合并后多数已转); 否则没确认的单源补入要人数对上才写入.
    on_list = [item for item in state.result.actors if item.gender != ActorGender.MALE]
    headcount = headcount_verdicts(
        stated,
        [
            *_listed_seats(on_list, official, matcher.same, state.approved_costars),
            *(seat for *_, seat in judged if seat is not None),
        ],
        official_complete=bool(official),
        males=len(state.result.actors) - len(on_list),
    )
    dropped = [
        item
        for item, verdict in zip(on_list, headcount[: len(on_list)], strict=True)
        if verdict is SeatVerdict.OFFICIAL_COUNT_MATCHED
    ]
    if dropped:
        _drop_listed(state, {item.name for item in dropped})
        for item in dropped:
            entry = costar_entry(
                _listed_extra(item, sources, matcher.same), CostarStatus.PENDING, CostarReason.OFFICIAL_COUNT_MATCHED
            )
            state.costars.append(entry)
        current().info(
            "costar held: official cast is complete by the stated headcount",
            number=state.number,
            names=[item.name for item in dropped],
            stated=stated,
            stage="supplement",
        )
    held = iter(headcount[len(on_list) :])
    verdicts_by_row = [next(held) if seat is not None else SeatVerdict.KEEP for *_, seat in judged]
    shared = _same_seat_extras(state, stated, sources, judged, verdicts_by_row, matcher.same)  # (fork)
    for index, ((extra, status, reason, _seat), verdict) in enumerate(zip(judged, verdicts_by_row, strict=True)):
        if index in shared:
            state.costars.append(costar_entry(extra, CostarStatus.PENDING, CostarReason.SAME_SEAT))
            continue
        if verdict is not SeatVerdict.KEEP:
            why = CostarReason(verdict.value)
            current().info(
                "costar held: official cast is complete by the stated headcount"
                if why is CostarReason.OFFICIAL_COUNT_MATCHED
                else "single-source costar held: headcount in the title does not match",
                number=state.number,
                name=extra.actor.name,
                stated=stated,
                groups=list(extra.groups),
            )
            state.costars.append(costar_entry(extra, CostarStatus.PENDING, why))
            continue
        if status is CostarStatus.ADOPTED and reason is CostarReason.IDENTITY_AMBIGUOUS:
            # 两个以上站点组都列了、名字照补, 但演员库几个实体都有这个名字、本片证据也定不出是谁: 待审交人指认挂哪个实体 (名字留在名单里)
            state.costars.append(costar_entry(extra, CostarStatus.PENDING, reason))
        else:
            state.costars.append(costar_entry(extra, status, reason))
        if status is CostarStatus.ADOPTED:
            # 同名异人按本片证据定出了实体的: 名单里写那个实体的展示名, 落库才挂得准
            shown = settle_display_names([extra.actor], state.actor_identity)[0]
            adopted.append((shown, extra.sources))
    # 用户采纳过、这次来源里却找不到的人: 记「来源已无」, 不能写成已补入; 已经在名单里的 (别的来源也列了) 仍记已补入.
    covered = [e.actor.name for e in extras]
    for name in approved_names:
        if any(matcher.same(name, other) for other in covered):
            continue
        listed = any(matcher.same(item.name, name) for item in state.result.actors)
        gone = ExtraCostar(actor=FilmActor(name=name), written={}, groups=())
        state.costars.append(
            costar_entry(gone, CostarStatus.ADOPTED if listed else CostarStatus.SOURCE_GONE, CostarReason.APPROVED)
        )
    if not adopted:
        _log_headcount_mismatch(state, stated, [])
        current().info("costars pending review", number=state.number, names=[e["name"] for e in state.costars])
        return
    keys = _apply_rescue_actors(state, adopted)
    # 补入的全名与名单里已有的短名是同一人 (演员库认得出; 短名同名多人时 find_extra_costars 认不出): 只留全名
    collapsed_list, collapsed = collapse_short_duplicates(state.result.actors, sources, state.actor_identity)
    if collapsed:
        state.result.actors = collapsed_list
        for short, full in collapsed.items():
            state.result.item_sources.get("actors", {}).pop(short, None)
            state.actor_sources.pop(short, None)
            state.actor_merge_warnings.append(f"{SHORT_DUPLICATE_WARNING}:{short}:{full}")
        state.primary_actors = list(dict.fromkeys(collapsed.get(n, n) for n in state.primary_actors))
    _log_headcount_mismatch(state, stated, [item.name for item, _ in adopted])
    rescue_keys = [key for key in keys if key in by_key]
    if rescue_keys:
        earlier = state.rescue_field_sources.get(str(MetadataField.ACTORS), [])  # (fork) 兜底补上的名单: 来源接在后面
        state.rescue_field_sources[str(MetadataField.ACTORS)] = list(dict.fromkeys([*earlier, *rescue_keys]))
    for key in rescue_keys:
        _record_source_ref(state.result, key, by_key[key].data)
        report = state.rescue_reports[key]
        report.fields = [*report.fields, str(MetadataField.ACTORS)]
        report.status = RescueStatus.ACCEPTED
        if key not in state.rescue_accepted:
            state.rescue_accepted.append(key)
    current().info(
        "costars supplemented",
        number=state.number,
        adopted=[(item.name, list(keys)) for item, keys in adopted],
        pending=[e["name"] for e in state.costars if e["status"] == str(CostarStatus.PENDING)],
    )


def _comparable(views: Sequence[SiteView]) -> bool:
    """参照里有没有任何一维可比的数据 (日期 / 时长 / 非空名单 / 可比标题)."""
    return any(v.dates or v.runtime is not None or v.actors or v.title_comparable for v in views)


def _rescue_references(graph: FetchGraph, state: ExecutionState) -> list[SiteView]:
    """兜底结果的参照: 前两段主群各站的视图; 没有主群 (全空或身份未定) 时用已定值标量合成一个; 再加上前面已通过核对的兜底结果.

    身份存疑 (``state.disputed``: 身份待审 / 第二段撤销过排除 / 权威站互相冲突) 时, 主群未必可信: 再加上那些存疑的权威站的视图,
    兜底结果与其中任何一个有冲突就会被丢弃 (``judge_rescue`` 取各参照冲突的并集).
    """
    # 按需站前两段只带着它的旧快照: 它不是这次取到的独立来源, 更不能拿旧快照去核对它自己的新结果.
    # 再贩页 (同片、不同发行) 的日期是另一次发行的, 不当兜底结果的日期参照 (它仍在主群里供演员 / 简介等)
    reissue = {key.split(":", 1)[0] for key in state.reissue}
    main = set(state.main_sites) - state.on_demand_sites - reissue
    views = build_views((node.site, state.usable.get(node.cache_key)) for node in graph.nodes if node.site in main)
    doubtful = {
        site
        for site in (*state.disputed, *(item.site for item in state.excluded.values() if item.needs_review))
        if site in AUTHORITATIVE_SITES and site not in main
    }
    extra = build_views((node.site, state.fetched.get(node.cache_key)) for node in graph.nodes if node.site in doubtful)
    # 前面通过核对的兜底结果当参照时不比演员: 兜底来源之间演员名单对不上由交叉验证处理 (互相矛盾 → 都不采用, 并提示),
    # 不能在这里把后一个当成不同片丢掉.
    earlier = [
        dataclasses.replace(view, actors=frozenset(), male_actors=frozenset())
        for view in build_views((c.node.site, c.data) for c in state.rescue_candidates)
    ]
    # 用户文件的证据胜出时它也是参照 (对立站已被排除, 兜底结果不能又是对立那部).
    # 参照取该判定所依据的视图: USER 档只用用户手改的字段.
    basis = (
        decision_basis(state.witness, state.witness_report.decision)
        if state.witness is not None
        and state.witness_report is not None
        and state.witness_report.decision in OVERRIDE_DECISIONS
        else None
    )
    witness = [basis] if basis is not None else []
    return [*(views or resolved_view(state.result)), *witness, *extra, *earlier]


def _rescue_supporters(graph: FetchGraph, state: ExecutionState, key: str) -> list[SiteView]:
    """兜底结果与参照冲突时可当「别的独立来源」的视图: 前两段取到、却不在主群里的站 (被排除 / 存疑的站) 与前面已通过核对的兜底结果;
    不含这个兜底站自己, 也不含旧 NFO."""
    main = set(state.main_sites)
    items = [
        (node.site, state.fetched.get(node.cache_key))
        for node in graph.nodes
        if node.cache_key != key and node.site not in main
    ]
    items += [(c.node.site, c.data) for c in state.rescue_candidates if c.node.cache_key != key]
    return build_views(items)


async def _adopt_rescue(
    graph: FetchGraph,
    state: ExecutionState,
    load_rules: LoadRules | None,
    queried: set[tuple[FacetKind, str]],
    rules: RulesByKind | None,
    load_actor_identity: LoadActorIdentity | None = None,
    check_costar_identity: CheckCostarIdentity | None = None,  # (fork)
) -> None:
    """交叉验证后采用: 只补空字段, 记下每个补上的字段来自哪些来源 (``state.rescue_field_sources``).

    - 标量 (标题 / 日期 / 片商 / 发行商 / 系列 / 导演 / 时长 / 简介 / 标签): 给了值的来源数 n=1 采用并提示单一来源;
      n>=2 且一致采用第一个 (一致的来源都记下); n>=2 不一致取靠前的并记字段分歧.
    - 封面 / 缩略图 / 剧照: 整项为空才补, 取靠前第一个有的 (不做表决).
    - 演员: 见 ``rescue.consensus_actors``; (fork) 只有一个站点组给出的人再过 ``_screen_single_source_cast`` (清单 R-01 / B-25).
    """
    cands = state.rescue_candidates
    if not cands:
        return
    by_key = {c.key: c for c in cands}

    async def fill(cand: RescueCandidate, fields: Collection[MetadataField]) -> set[MetadataField]:
        # 规则表 (剔除 / 别名) 在候选之间传递: 前一个候选查过的名字不会再查, 后一个候选要拿得到.
        nonlocal rules
        filled, rules = await _fill_from_rescue(graph, state, cand.node, cand.data, load_rules, queried, rules, fields)
        return filled

    contributors: dict[str, list[SourceKey]] = state.rescue_field_sources
    for name in ALL_FIELDS:
        if name is MetadataField.ACTORS:
            continue
        values = [(c.key, v) for c in cands if name in c.wanted and (v := candidate_value(name, c.data)) is not None]
        if not values:
            continue
        if is_image_field(name):
            for key, _ in values:
                cand = by_key[key]
                if name in await fill(cand, {name}):
                    contributors[str(name)] = [key]
                    break
            continue
        choice = choose_scalar(name, values)
        if choice is None:
            continue
        for index, key in enumerate(choice.order):
            cand = by_key[key]
            filled = await fill(cand, {name})
            if name not in filled:
                continue
            contributors[str(name)] = list(choice.supporters) if index == 0 else [key]
            if choice.status is ScalarStatus.SINGLE:
                state.rescue_notes.append(rescue_note(RescueNoteKind.SINGLE_SOURCE, str(name), choice.values, key))
            elif choice.status is ScalarStatus.DISAGREED:
                state.rescue_notes.append(rescue_note(RescueNoteKind.FIELD_DISAGREEMENT, str(name), choice.values, key))
            break
    _append_rescue_stills(state.result, cands)
    stale_actors = _actors_from_stale(state)
    if not has_non_male_actor(state.result) or stale_actors:
        raw_lists = [(c.key, c.data.actors) for c in cands if MetadataField.ACTORS in c.wanted]
        await _load_names_identity(load_actor_identity, state, [actors for _, actors in raw_lists])
        screened = _male_screen(state, raw_lists).sources  # 兜底候选与主合并同一套男演员规则
        consensus = consensus_actors(screened, state.actor_identity)  # (fork) 按演员库实体认同一人
        listed = {key: [a.name for a in non_male_actors(actors)] for key, actors in screened}
        listed = {key: names for key, names in listed.items() if names}
        if consensus.contradict:
            state.rescue_notes.append(rescue_note(RescueNoteKind.ACTORS_CONTRADICT, str(MetadataField.ACTORS), listed))
            current().warning("rescue actor lists contradict each other, none adopted", sources=list(listed))
        elif consensus.adopted:
            if stale_actors:
                # 退回的旧名单让位给兜底取回的新名单 (新名单比旧的少也照样换, 丢掉的名字写进提示, 第二层能追查);
                # 名单相关的状态一起清空, 兜底没有采用任何人时一起原样恢复
                saved = (
                    list(state.result.actors),
                    state.result.field_sources.get(MetadataField.ACTORS),
                    dict(state.result.item_sources.get("actors", {})),
                    {name: list(keys) for name, keys in state.actor_sources.items()},
                    list(state.primary_actors),
                )
                old_source = str(saved[1])
                state.result.actors = []
                state.result.field_sources.pop(MetadataField.ACTORS, None)
                state.result.item_sources["actors"] = {}
                state.actor_sources = {}
                state.primary_actors = []
            chosen = await _screen_single_source_cast(state, consensus.adopted, check_costar_identity)  # (fork)
            keys = _apply_rescue_actors(state, chosen)
            if stale_actors and not keys:
                state.result.actors, source, items, state.actor_sources, state.primary_actors = saved
                if source is not None:
                    state.result.field_sources[MetadataField.ACTORS] = source
                state.result.item_sources["actors"] = items
            elif stale_actors:
                kept = {gender_key(item.name) for item in state.result.actors}
                dropped = [item.name for item in saved[0] if gender_key(item.name) not in kept]
                if dropped:
                    state.rescue_notes.append(
                        rescue_note(
                            RescueNoteKind.ACTORS_REPLACED,
                            str(MetadataField.ACTORS),
                            {old_source: dropped},
                            keys[0],
                        )
                    )
            if keys:
                contributors[str(MetadataField.ACTORS)] = keys
                for key in keys:
                    _record_source_ref(state.result, key, by_key[key].data)
                if not consensus.single:  # (fork) 只有一份名单列了的人交给共演补充判
                    state.rescue_leftovers = state.costar_triggered = True
                if consensus.single:
                    state.rescue_notes.append(
                        rescue_note(RescueNoteKind.SINGLE_SOURCE, str(MetadataField.ACTORS), listed, keys[0])
                    )
    for cand in cands:
        if cand.node.site in state.on_demand_sites:
            continue  # 按需站的字段已在 ``_reassemble_on_demand`` 里按字段链重取, 报告在那里写
        report = state.rescue_reports[cand.key]
        report.fields = [name for name, keys in contributors.items() if cand.key in keys]
        if report.fields:
            report.status = RescueStatus.ACCEPTED
            state.rescue_accepted.append(cand.key)
    current().info(
        "rescue adopted",
        number=state.number,
        fields={name: list(keys) for name, keys in contributors.items()},
        notes=[(n["kind"], n["field"]) for n in state.rescue_notes],
    )


MGS_EDITION_NOTE = "mgs_edition"
"""``field_notes['runtime']``: 片长取自 MGS 配信页 (``mgstage`` / ``wayback_mgstage``), 与 DMM 的 DVD 片长不同: 文件是 MGS 配信版 (可能含特典), 后接 ``:<来源键>``."""


_MGS_OR_NFO = MGS_RUNTIME_SITES | {str(SiteName.LOCAL_NFO)}


def _note_mgs_runtime(state: ExecutionState, key: SourceKey) -> None:
    """(fork) 片长取自 MGS 配信页且别的来源给了不同的片长: 记 ``mgs_edition:<键>``, 之后能看出片长为什么与 DMM 不同."""
    data = state.usable.get(key)
    if data is None or data.runtime is None or key.split(":", 1)[0] not in MGS_RUNTIME_SITES:
        return
    others = {
        d.runtime
        for k, d in state.usable.items()
        if d is not None and d.runtime and k.split(":", 1)[0] not in _MGS_OR_NFO
    }
    if not others or data.runtime in others:
        return
    notes = state.field_notes.setdefault(str(MetadataField.RUNTIME), [])
    note = f"{MGS_EDITION_NOTE}:{key}"
    if note not in notes:
        notes.append(note)


def _adopt_mgs_runtime(state: ExecutionState) -> None:
    """(fork) 网页存档里的 MGS 旧页 (``wayback_mgstage``) 通过身份核对后, 它的片长与文件吻合、现有片长与文件对不上时, 片长改取它:
    文件就是 MGS 配信版 (照 ``_runtime_chain`` 取「第一个与文件吻合的值」的口径). 不吻合不动 (快照只留作证据). 兜底采用只补空字段,
    片长已有值, 所以这里单独改写, 并把依据记进 ``field_sources`` / ``rescue_field_sources`` / ``field_notes``."""
    fd = state.witness.file_duration if state.witness is not None else None
    if fd is None or fd.matches(state.result.runtime):
        return
    for cand in state.rescue_candidates:
        if cand.node.site != SiteName.WAYBACK_MGSTAGE or not cand.data.runtime or not fd.matches(cand.data.runtime):
            continue
        state.result.runtime = cand.data.runtime
        state.result.field_sources[MetadataField.RUNTIME] = cand.key
        state.rescue_field_sources[str(MetadataField.RUNTIME)] = [cand.key]
        _record_source_ref(state.result, cand.key, cand.data)
        notes = state.field_notes.setdefault(str(MetadataField.RUNTIME), [])
        notes.append(f"{MGS_EDITION_NOTE}:{cand.key}")
        report = state.rescue_reports.get(cand.key)
        if report is not None:
            report.fields = [str(MetadataField.RUNTIME)]
            report.status = RescueStatus.ACCEPTED
            state.rescue_accepted.append(cand.key)
        return


CDN_PROBE_TTL = timedelta(days=30)
"""快照里的图床探测结果在这么久内直接复用, 不重探."""


async def _cdn_probe_result(
    state: ExecutionState,
    cand: RescueCandidate,
    probe: Callable[[MediaMetadata], Awaitable[tuple[list[str], list[str]]]],
) -> tuple[list[str], list[str]]:
    """(fork) 图床探测只在这个站本次真被请求时才发 HEAD, 结果连同时间记进它的快照; 只读快照的站 (``cache_only_sites`` / ``frozen_sites``,
    没点名请求) 不探测, 只用快照里已有的结果 (没有就没有); 探测过且没过期的结果直接复用."""
    saved = cand.data.cdn_probe
    if saved is not None:
        try:
            probed = datetime.fromisoformat(saved.probed_at)
            age = datetime.now(UTC) - (probed if probed.tzinfo is not None else probed.replace(tzinfo=UTC))
        except ValueError:
            age = None
        if age is not None and age < CDN_PROBE_TTL:
            return list(saved.thumbs), list(saved.posters)
    if cand.node.site in _CACHE_ONLY_SITES.get() or cand.node.site in state.frozen_sites:
        return (list(saved.thumbs), list(saved.posters)) if saved is not None else ([], [])
    try:
        thumbs, posters = await probe(cand.data)
    except Exception:  # (fork) 图床没问到: 不记探测时间 (下次再探), 先用快照里已有的结果
        current().warning("cdn probe failed", site=cand.node.site, exc_info=True)
        return (list(saved.thumbs), list(saved.posters)) if saved is not None else ([], [])
    stamp = CdnProbe(thumbs=thumbs, posters=posters, probed_at=datetime.now(UTC).isoformat())
    cand.data.cdn_probe = stamp
    stored = state.fetched.get(cand.key)
    if stored is not None and stored is not cand.data:
        stored.cdn_probe = stamp
    return thumbs, posters


async def _dmm_cdn_fallback(state: ExecutionState, crawlers: Mapping[str, CrawlerLike]) -> None:
    """DMM 详情页已 404、但图床还在: 封面 / 海报采用之后仍为空时, 让通过身份核对的存档来源按它核对过的 cid 拼图床地址并探测.

    只对已通过核对的兜底候选做 (cid 来自它的存档原页网址, 不凭番号猜); 探测到的地址作封面 / 海报候选, 来源记这个兜底站.
    """
    result = state.result
    if result.thumb_urls and result.poster_urls:
        return
    for cand in state.rescue_candidates:
        probe: Callable[[MediaMetadata], Awaitable[tuple[list[str], list[str]]]] | None = getattr(
            crawlers.get(cand.node.site), "probe_cdn_images", None
        )
        if probe is None:
            continue
        key = cand.key
        thumbs, posters = await _cdn_probe_result(state, cand, probe)
        filled: list[MetadataField] = []
        if not result.thumb_urls and thumbs and MetadataField.THUMB_URLS in cand.allowed:
            result.thumb_urls = list(dict.fromkeys(thumbs))
            result.item_sources["thumb_urls"] = dict.fromkeys(result.thumb_urls, key)
            filled.append(MetadataField.THUMB_URLS)
        if not result.poster_urls and posters and MetadataField.POSTER_URLS in cand.allowed:
            result.poster_urls = list(dict.fromkeys(posters))
            result.item_sources["poster_urls"] = dict.fromkeys(result.poster_urls, key)
            filled.append(MetadataField.POSTER_URLS)
        if not filled:
            continue
        report = state.rescue_reports[key]
        for name in filled:
            state.rescue_field_sources.setdefault(str(name), []).append(key)
            report.fields.append(str(name))
        report.status = RescueStatus.ACCEPTED
        if key not in state.rescue_accepted:
            state.rescue_accepted.append(key)
        _record_source_ref(result, key, cand.data)
        current().info("images rebuilt from dmm cdn", number=state.number, site=key, fields=[str(f) for f in filled])
        if result.thumb_urls and result.poster_urls:
            return


def _record_source_ref(result: AggregatedMetadata, key: SourceKey, data: MediaMetadata) -> None:
    """兜底站被采用时, 与正常路径 (``_collect_refs``) 一样同时记它的页面地址和站内 ID (只补没有的)."""
    if data.source_url:
        result.source_urls.setdefault(key, data.source_url)
    if data.external_id:
        result.external_ids.setdefault(key, data.external_id)


def _append_rescue_stills(result: AggregatedMetadata, cands: Sequence[RescueCandidate]) -> None:
    """剧照已有时, 把兜底站 (允许补剧照的) 的剧照排在最后, 只作下载兜底 (Q46).

    前面各站的图都下不到 (下架换成占位图、地址失效) 时 ``acquire_extrafanart`` 按站点顺序轮到它们; 前面能下到就用不上.
    不算「补上」的字段: ``field_sources`` / ``rescue_field_sources`` 不记, 已有站点的顺序不变.
    """
    if not any(result.extrafanart_urls.values()):
        return
    for cand in cands:
        if (
            MetadataField.EXTRAFANART in cand.allowed
            and cand.data.extrafanart
            and cand.key not in result.extrafanart_urls
        ):
            result.extrafanart_urls[cand.key] = list(dict.fromkeys(cand.data.extrafanart))


async def _fill_from_rescue(
    graph: FetchGraph,
    state: ExecutionState,
    node: FetchNode,
    data: MediaMetadata,
    load_rules: LoadRules | None,
    queried: set[tuple[FacetKind, str]],
    rules: RulesByKind | None,
    fields: Collection[MetadataField],
) -> tuple[set[MetadataField], RulesByKind | None]:
    """把 ``fields`` 里的标量 / 图片类字段从这个兜底结果补进去 (只补空), 返回实际补上的字段与更新后的规则表.

    标量借 ``_resolve_scalars`` (已有 ``field_sources`` 的字段跳过, 分类字段照常过治理规则), 封面 / 缩略图 / 剧照只在整项为空时补,
    来源标站名 (``field_sources`` / 剧照按站键). 演员不走这里 (``_apply_rescue_actors``).
    """
    key = node.cache_key
    before_sources = dict(state.result.field_sources)
    scalar = [f for f in fields if f is not MetadataField.ACTORS]
    only = FetchGraph(
        nodes=[node],
        field_chains={field: [node] if field in scalar else [] for field in ALL_FIELDS},
        field_language=graph.field_language,
    )
    rules = await _load_rules(load_rules, only, state, queried, base=rules)
    _resolve_scalars(only, state, rules)
    result = state.result
    filled = {f for f in scalar if f in result.field_sources and f not in before_sources}
    if result.field_sources.get(MetadataField.RELEASE) == key:
        result.release_physical = result.release_physical or data.release_physical
        result.release_digital = result.release_digital or data.release_digital
    if MetadataField.POSTER_URLS in fields and not result.poster_urls and data.poster_urls:
        result.poster_urls = list(dict.fromkeys(data.poster_urls))
        result.item_sources["poster_urls"] = dict.fromkeys(result.poster_urls, key)
        filled.add(MetadataField.POSTER_URLS)
    if MetadataField.THUMB_URLS in fields and not result.thumb_urls and data.thumb_urls:
        result.thumb_urls = list(dict.fromkeys(data.thumb_urls))
        result.item_sources["thumb_urls"] = dict.fromkeys(result.thumb_urls, key)
        filled.add(MetadataField.THUMB_URLS)
    if MetadataField.EXTRAFANART in fields and not any(result.extrafanart_urls.values()) and data.extrafanart:
        result.extrafanart_urls = {key: list(data.extrafanart)}
        filled.add(MetadataField.EXTRAFANART)
    if filled:
        _record_source_ref(result, key, data)
    return filled, rules


def _apply_rescue_actors(
    state: ExecutionState, adopted: Sequence[tuple[FilmActor, tuple[SourceKey, ...]]]
) -> list[SourceKey]:
    """兜底来源补演员 (只补非男优, 名单已由 ``consensus_actors`` 定好); 返回给出了被采用名字的来源键.

    现有名单为空: 整份用这些非男优, ``field_sources[actors]`` 记第一个来源键.
    现有名单只有男优: 原名单后面接上 (按 ``gender_key`` 去重), ``field_sources[actors]`` 不变,
    补入的名字记进 ``actor_sources`` (任务结果「演员由多个来源合并补入」), 来源写全部给出该名字的兜底键.
    """
    result = state.result
    # 男演员规则与主合并一致 (演员库确认的男演员、受保护与变性题材判断同一套); 去掉的人不补, 补上人之后不再是「女演员不详」.
    by_source: dict[SourceKey, list[FilmActor]] = {}
    for item, keys in adopted:
        by_source.setdefault(keys[0], []).append(item)
    removed = set(_male_screen(state, list(by_source.items())).removed)
    adopted = [(item, keys) for item, keys in adopted if item.name not in removed]
    if not adopted:
        return []
    notes = state.field_notes.get(str(MetadataField.ACTORS))
    if notes and FEMALE_UNKNOWN_NOTE in notes:
        remaining = [n for n in notes if n != FEMALE_UNKNOWN_NOTE]
        if remaining:
            state.field_notes[str(MetadataField.ACTORS)] = remaining
        else:
            state.field_notes.pop(str(MetadataField.ACTORS), None)
    if not result.actors:
        result.actors = [item.model_copy() for item, _ in adopted]
        first = adopted[0][1][0]
        result.field_sources[MetadataField.ACTORS] = first
        for item, keys in adopted:
            # 第一个来源之外的来源是佐证; 记进「合并补入」, 任务结果与证据过滤都看得到.
            extra = [key for key in keys if key != first]
            if extra:
                state.actor_sources.setdefault(item.name, []).extend(extra)
        return list(dict.fromkeys(key for _, keys in adopted for key in keys))
    known = {gender_key(item.name) for item in result.actors}
    added: list[tuple[FilmActor, tuple[SourceKey, ...]]] = []
    for item, keys in adopted:
        if (name_key := gender_key(item.name)) in known:
            continue
        known.add(name_key)
        added.append((item, keys))
    if not added:
        return []
    result.actors = [*result.actors, *(item.model_copy() for item, _ in added)]
    for item, keys in added:
        state.actor_sources.setdefault(item.name, []).extend(keys)
    return list(dict.fromkeys(key for _, keys in added for key in keys))
