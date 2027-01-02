import asyncio
import contextlib
import copy
import dataclasses
import hashlib
import re
from collections.abc import Callable, Collection, Iterable, Mapping, Sequence
from datetime import UTC, datetime
from functools import partial
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal, Protocol

import structlog
from structlog.contextvars import bind_contextvars

from .. import failures, operator_context, task_issues
from ..aggregate import (
    ALL_FIELDS,
    SCALAR_FIELDS,
    AggregatedMetadata,
    CrawlerLike,
    FieldLanguage,
    RuleQuery,
    acceptable_text,
    aggregate,
    anchor_priority,
    asked_rescue_sites,
    cache_only_sites,
    compile_priority,
    field_source_key,
    fresh_sites,
    frozen_snapshots,
    rejudge_identity_marks,
    title_noise_patterns,
    void_witness_marks,
)
from ..aggregate.actor_merge import (
    OFFICIAL_ACTOR_SITES,
    ActorEntity,
    name_keys,
)
from ..aggregate.actor_site_ids import actor_site_id_entries
from ..aggregate.barred import barred_fields, conflict_barred, withdrawn_images, withdrawn_links  # (fork)
from ..aggregate.cast_explain import annotate_from_result  # (fork, Q336)
from ..aggregate.content_retype import retyped  # (fork)
from ..aggregate.costar_gate import unasked_cast_sites  # (fork)
from ..aggregate.edition_decision import FILE_CONFLICT_TEXT, EditionTolerance  # (fork)
from ..aggregate.engine import (
    ACTORS_UNKNOWN_NOTE,
    FEMALE_UNKNOWN_NOTE,
    ON_DEMAND_NOT_TRIGGERED,
    CheckCostarIdentity,
    RoutedCrawler,  # (fork)
    void_rule_marks,
)
from ..aggregate.identity import (
    RESCUE_UNVERIFIED_DIMENSION,
    WitnessDecision,
    build_views,
    is_legacy_mark,
    is_nfo_tainted_mark,
    is_nfo_witness_mark,
    released_status,
    without_nfo_witness,
)
from ..aggregate.maker_composite import MakerLexicon
from ..aggregate.models import FetchAttempt, ObservationCollector, SiteObservation
from ..aggregate.pinned import pinned_urls  # (fork)
from ..aggregate.reconcile import (
    NFO_NEVER_FIELDS,
    RECONCILE_FIELDS,
    FieldComparison,
    FieldValue,
    Verdict,
    base_site,
    reconcile,
)
from ..aggregate.reference_works import ReferenceWorks  # (fork, Q563)
from ..aggregate.rescue import CostarIdentity, CostarReason, CostarStatus, evidence_raw, written_raw
from ..aggregate.same_number_cache import same_number_states
from ..aggregate.same_number_consensus import (
    current_refetch_deferred,
    current_refetch_hints,
    hint_from_dict,
    refetch_deferred_scope,
)
from ..aggregate.series_gate import SeriesCensus
from ..aggregate.special_edition import apply_unfound_special_edition
from ..aggregate.stale import (
    IDENTITY_MARK,
    REASON_AMBIGUOUS,
    REASON_NFO_NOT_FOUND,
    StalePlan,
    current_sources,
    is_identity_marked,
    released_dims,
    stale_marks,
    stale_reason,
    stale_sites,
)
from ..aggregate.tag_fallback import fallback_tag_sources  # (fork) 标签收敛后一个不剩时按字段链换站
from ..aggregate.unmask import (
    SWAP_FIELDS,
    Decisions,
    FieldUnmask,
    SpanDecision,
    UnmaskOptions,
    UnmaskSpan,
    UnmaskStatus,
    dmm_series_id_of,
    has_word_mask,
    load_lexicon,
    set_field_value,
    swap_masked_sources,
    unmask_metadata,
)
from ..aggregate.unmask_llm import UnmaskAsker, count_askable, reopen_held, resolve_with_llm
from ..aggregate.unmask_tags import TagRestore, restore_censored_tags, source_tags
from ..aggregate.unmask_word import apply_word_decisions, keep_filled
from ..compilation.covers import defer_offer, stored_covers  # (fork)
from ..compilation.service import apply_compilation_tag  # (fork)
from ..config import NfoConfig
from ..crawlers.cast_names import cast_roster_scope  # (fork)
from ..crawlers.hint import can_distinguish
from ..crawlers.models import FileDuration, FilmActor, MediaMetadata, SearchHint, SearchQuery
from ..crawlers.parsing import fold_number
from ..crawlers.r18dev.edition_cache import edition_rows_scope  # (fork) 一次刮削内共用镜像查询 (台账 Q179)
from ..crawlers.same_number import Candidate, current_undecided, path_years, report_undecided, undecided_scope
from ..crawlers.series_page import series_page_wanted, stored_series_works  # (fork)
from ..crawlers.site_roles import RESCUE_SOURCE_IDS, builtin_descriptors
from ..crawlers.sites.avwiki import alt_slug as avwiki_alt_slug  # (fork)
from ..crawlers.sites.javlibrary import JavLibraryCrawler  # (fork, Q563)
from ..crawlers.sites.local_nfo import find_legacy_nfo, is_own_output, nfo_source_page, parse_nfo
from ..db.facet_rules import RulesByKind
from ..db.models import (
    RULE_REASON_PREFIX,
    RULE_REVIEW_EDITION,
    DuplicateResolution,
    DuplicateReviewStatus,
    FacetDedupSource,
    FacetKind,
    IdentityResolution,
    IdentityReviewStatus,
    Metadata,
    NfoFieldReview,
    NfoReviewStatus,
    TaskStatus,
    TaskType,
    UnresolvedKind,
)
from ..db.raw_archive import (
    ArchiveWriteError,  # (fork)
    payload_sha256,
)
from ..db.repo_types import MANUAL_FIELD_SOURCE, FacetGroupDraft, parse_genre_codes
from ..db.repos.costars import PAGE_ADDED
from ..db.repos.metadata import KEEPABLE_FIELDS
from ..db.repos.unmask import decisions_by_field
from ..db.siblings import match_sibling, year_of
from ..enums import ActorGender, DownloadableResource, Language, MetadataField, SiteName
from ..lineage import runtime as lineage_runtime
from ..lineage.cast_changes import (  # (fork, Q336)
    CastChange,
    CastMember,
    CastTrigger,
    CastWrite,
    ChangeKind,
    CoverageGap,
    Reason,
    TriggerKind,
    diff_cast,
    render_reason_text,
)
from ..lineage.first_layer import FirstLayer, held_in_current, match_first_layer  # (fork)
from ..lineage.guard import lineage_write
from ..lineage.image_drift import (
    covers_digest,
    duga_was_compared,
    hd_digest,
    image_drift,
    inputs_digest,
    last_materialized,
    record_materialized,
)  # (fork)
from ..lineage.recompute import keep_for_model
from ..lineage.recompute_settle import settle_adopted  # (fork)
from ..lineage.recorder import BARRED_STATES, record_scrape, settings_fingerprint, site_state
from ..lineage.store import TRANSLATIONS, LineageStore
from ..lineage.translation_link import made_from_voided_text  # (fork)
from ..lineage.trigger import trigger_for_task  # (fork, Q336)
from ..llm import offline
from ..llm.cache import BASIS_RANK, BASIS_UNKNOWN, basis_rank
from ..llm.failures import (
    UNAVAILABLE_KINDS,
    FailureEvent,
    TranslationFailureKind,
    collect_failures,
    record_failure,
    record_plot_flawed,
    record_plot_kept,
    record_plot_residue,
)
from ..llm.protocol import OverviewTranslator, TranslationCacheWriter, TranslationOutputs
from ..llm.rulings import attach_scope_metadata, current_scope, ruling_scope
from ..llm.stand_in import assign_roles, playing
from ..llm.term_guard import compiled_term, fewer_term_guards, lost_glossary, protect, unromanized_glossary
from ..llm.term_keep import KEPT_NOTE_PREFIX, MODEL_NOTE_PREFIX, judge_residue, kana_residue, stray_kana
from ..llm.translation_check import check_translation, severity
from ..llm.translation_log import TranslationEvent, mark_stored, translation_log
from ..llm.translator import (
    LLMTranslator,
    PriorTranslation,
    asking_backup,
    asking_from,
    echoes_source,
    prior_translations,
    rejection_reason,
    translating_for,
)
from ..media import MaterializedImages, RatioGate, materialize_images
from ..media.cover_hash import CoverFacts
from ..media.cover_orient import has_real_poster, poster_crop_origin, sample_jacket, settled_hd_covers
from ..media.dmm_dvd_cover import (
    PROBED_SOURCE,
    DvdCoverMemory,
    film_edition_suffix,
    head_alive,
    plan_dvd_cover,
    trace_note,
    unverified_cids,
)
from ..media.duga_cover import (  # (fork) DUGA / 版次官网大封面
    COMPARE_NOTES,
    DUGA_SOURCE,
    RETRY_NOTES,
    USED_NOTE,
    duga_covers,
    is_duga,
)
from ..media.pipeline import first_samples
from ..media.placeholders import size_policy_from_config
from ..media.rejections import release_scope, retry_scope  # (fork)
from ..media.resource_store import (
    IMAGE_FETCH_EGRESS,
    track_local_failures,  # (fork)
    unscaled_size,
)
from ..net.errors import FailureReason, SourceError
from ..net.site_session import backfill_share_scope  # (fork)
from ..observability import current
from ..observability.models import SiteOutcomeKind, SiteOutcomeRecord, failed_site_reasons
from ..observability.provenance import ProvenanceStage
from ..observability.recorder import get_task_id
from ..organize.legacy_assets import find_legacy_assets
from ..parsing import ContentType
from ..parsing.actor_scrub import scrub_actor_name
from ..parsing.placeholder import is_placeholder
from ..plugins.models import SourceDescriptor, SourceTrait
from ..release_version.service import pending_duration_review  # (fork)
from ..sources import runtime as sources_runtime
from ..sources.answered import known_misses_scope, misses_in  # (fork)
from ..sources.resource_context import ResourceSites, resource_context
from ..utils.language import (
    has_kana,
    is_chinese_with_kana,
    is_garbled,
    looks_chinese_not_japanese,
    needs_llm_translation,
)
from ..utils.refusal import is_translation_refusal
from ..utils.text import looks_repetitive, normalize_long_text, strip_promo_boilerplate, strip_title_noise
from . import (
    backfill_run,
    image_missing,  # (fork)
    site_failures,  # (fork)
)
from ._common import ensure_oshash, finalize_media_file, record_provenance_by_stage
from .actor_enqueue import ACTOR_FOLLOWUP_PRIORITY, actors_needing_scrape
from .actor_online import online_only_decision
from .actor_site_backfill import BACKFILL_PRIORITY  # (fork)
from .actor_stage_name import StageNameUpdater  # (fork)
from .archive_gap import ARCHIVE_SITE, INCOMPLETE, archive_gap_entry  # (fork)
from .cast_roster import CastRosterCache  # (fork)
from .conflict_rules import (
    NOTE_ADOPTED,
    NOTE_ADOPTED_MALE,
    RuleContext,
    adopted_extras,
    genders_from_raw,
    is_adopted,
    load_actor_identity,
    male_actor_names,
)
from .cover_review import check_covers
from .crack_tags import apply_crack_tags, save_crack_tags  # (fork)
from .duplicates import register_duplicates
from .duration_review import check_durations, release_completed_copy
from .file_witness import (
    build_file_witness,
)
from .genre_canon import DEFAULT_TAG_TARGET, GenreCanonService
from .hot_source import IMAGES_SCOPES, TRANSLATE_SCOPES, HotSource, log_hot_change
from .identity import merge_site_findings, site_part_of, source_identity_finding, update_identity
from .javdb_preview import carry_preview_mark, javdb_preview  # (fork)
from .legacy_nfo import (
    NFO_SOURCE,
    ImportOutcome,
    SnapshotImport,
    fill_from_nfo,
    fill_missing,
    set_field,
)
from .models import (
    ActorScrapePayload,
    CacheKind,
    CostarEntry,
    ExcludedSource,
    FieldDisagreement,
    LegacyNfoSummary,
    OrganizePayload,
    RescueNote,
    RescueSiteReport,
    ScrapePart,
    ScrapePayload,
    ScrapeResult,
    TranslationFailure,
    WitnessOutcome,
)
from .online_check import askable_sites, note_online_scrape, reference_query, remembered_misses  # (fork)
from .performer_flag_sync import queue_performer_flag_recompute  # (fork)
from .pinned_urls import pinned_for_scrape  # (fork)
from .preferred_content_id import library_preferred_ids  # (fork)
from .protocol import FollowupTask, TaskHandler, TaskResult
from .rescue_failures import named_site_answers, record_rescue_report  # (fork)
from .scrape_cover import run_cover_round, with_thumb_sources  # (fork) 封面兜底
from .scrape_keep import fields_left_without_images, restored_images  # (fork) 没取到图时不清掉现有的
from .scrape_parts import (  # (fork) 按部分重刮
    IMAGE_FIELDS,
    PartsScope,
    cover_not_obtained,
    covers_missing,
    image_sites,
    sites_without_snapshot,
    stills_round_sites,
)
from .scrape_sandbox import (
    SandboxOutcome,
    build_sandbox_raw,
    current_sandbox,
    current_snapshots,
    unmask_review_of,
    unmask_spans_of,
)  # 离线重算的沙盒 (``RECOMPUTE``)
from .scrape_stills import run_stills_round  # (fork) 下架片剧照兜底
from .source_gaps import note_source_gaps  # (fork)
from .translate_terms import film_terms, named_in_text, source_credits, split_parenthetical
from .translation_retry import mostly_chinese, plot_outcome, retry_followups  # (fork) 译文不合格排到队尾重译
from .untouched_context import LockSnapshot, plan_lock_release, user_locked

logger = structlog.get_logger()


async def _register_library_duplicates(repo: Repository, meta: Metadata) -> list[int]:
    """(fork) 库内重复登记 (``register_duplicates``). 影片绑定的文件不足 2 个时谈不上重复: 不去读磁盘 (离线采用一批上千部, 逐部到 NAS 上核对文件在不在
    是白费), 只把留着的待确认项记为 ``SOURCE_CHANGED``."""
    if meta.id is None:
        return []
    files = await repo.get_media_by_metadata_id(meta.id)
    if len(files) > 1:
        return await register_duplicates(repo, meta)
    for media in files:
        review = await repo.get_duplicate_review_by_media(media.id) if media.id is not None else None
        if review is not None and review.id is not None and review.status is DuplicateReviewStatus.PENDING:
            await repo.resolve_duplicate(review.id, DuplicateResolution.SOURCE_CHANGED, only_pending=True)
    return []


def _scope_answered(site: object, frozen_sites: Collection[str], payload: ScrapePayload) -> bool:
    """兜底报告里这一项是站点这次的答复: 限定了站的刮削 (``parts`` / ``only_sites``) 里只读快照的站不是."""
    limited = bool(payload.only_sites) or bool(payload.parts)
    name = str(site).split(":", 1)[0]
    return not (limited and name in frozen_sites and name not in payload.only_sites)


def _residue_names(terms: tuple[Sequence[str], Sequence[str], Sequence[str]]) -> tuple[str, ...]:
    """残留假名核对时要先去掉的名字: 必需与别名, (fork) 以及简介里出现的片商 / 系列 / 厂牌名 (原样保留的专名, 如「素人ホイホイえろきゅん」, 不算漏译)."""
    return (*terms[0], *terms[1], *terms[2])


def _kana_residue(text: str, terms: tuple[Sequence[str], Sequence[str], Sequence[str]]) -> list[str]:
    """译文去掉这部片的人名 (必需与别名) 与汉字名后的假名注音后残留的连续假名段 (口径见 ``llm/term_keep.py``)."""
    return kana_residue(text, _residue_names(terms))


def _worth_reasking(text: str, plot: str, terms: tuple[Sequence[str], Sequence[str], Sequence[str]]) -> bool:
    """(fork) 译文里有没译的假名, 值得跳过缓存再问一次; 不足 4 个字的短残段也算, 但只有重译的残段更少才换 (``_retry_worse``)."""
    return bool(_kana_residue(text, terms)) or stray_kana(text, plot, _residue_names(terms)) > 0


UNAVAILABLE_STREAK_LOG_EVERY = 50
"""翻译服务连续不可用时的汇总告警间隔 (部数): 第 3 部记一条, 其后每 50 部再记一条, 不逐部刷屏."""
UNAVAILABLE_STREAK_FIRST = 3


def summarize_translation_failures(failed: Sequence[str], events: Iterable[FailureEvent]) -> list[TranslationFailure]:
    """把收集到的失败事件按 (字段, 原因, 状态码) 合并计数, 只留 ``failed`` 里的字段; 没有事件的字段记为原因未知.

    重问策略 (``FailureEvent.retry``) 只是附加信息, 不参与分组: 同组里取第一个出现的策略.
    """
    counts: dict[tuple[str, TranslationFailureKind, int | None], int] = {}
    retries: dict[tuple[str, TranslationFailureKind, int | None], str] = {}
    for event in events:
        key = (str(event.field), event.kind, event.status_code)
        if key[0] in failed:
            counts[key] = counts.get(key, 0) + 1
            if event.retry is not None:
                retries.setdefault(key, event.retry)
    seen = {key[0] for key in counts}
    for name in failed:
        if name not in seen:
            counts[(name, TranslationFailureKind.OTHER, None)] = 1
    order = {name: i for i, name in enumerate(failed)}
    return [
        TranslationFailure(field=name, kind=kind, status_code=status, retry=retries.get((name, kind, status)), count=n)
        for (name, kind, status), n in sorted(counts.items(), key=lambda kv: (order[kv[0][0]], kv[0][1], kv[0][2] or 0))
    ]


if TYPE_CHECKING:
    from ..aggregate import AggregateResult
    from ..app.alerts import SystemAlert
    from ..config import HotSettings
    from ..db.models import MediaFile
    from ..db.repository import Repository
    from ..lineage.image_drift import Materialized
    from ..llm import Translator
    from ..llm.adjudicator import ConflictAdjudicator
    from ..media import ResourceStore
    from ..net.http import WebClient

# 进度: 聚合按已满足标量字段计数; 其后固定两步 (物化图片 / 持久化).
_PROGRESS_POST_STEPS = 2


class SiblingSelectionError(Exception):
    """同号条目里挑不出这次要刮的那一个 (指名的 variant 已不存在, 或有多个候选无从判断); 刮削任务失败, 不新建条目."""


@dataclasses.dataclass(frozen=True, slots=True)
class _Identified:
    variant: str
    hint: SearchHint | None
    ambiguous: bool
    """同号有兄弟条目, 却没有任何线索区分这是哪一部片 (``hint`` 为空)."""


class CrawlerFactoryLike(Protocol):
    async def get_crawlers(self, names: Iterable[str]) -> dict[str, CrawlerLike]: ...


def _unmask_options(hot: HotSettings) -> UnmaskOptions:
    return UnmaskOptions(
        lexicon_auto=hot.unmask.lexicon_auto,
        maker_masks=hot.unmask.maker_masks,
        minor_words=hot.unmask.minor_words,
    )


RELEASE_MIN_CONFIDENCE = 0.8
"""解除 held 的身份答复至少要有的把握 (与 ``nfo_import.min_confidence`` 取较大者): 解除会让另一部片的值进库, 比一般的字段裁决更谨慎."""


ON_DEMAND_FALLBACK_ALERT = "on_demand_fallback"
"""系统告警 code: 主路由除按需站外一个来源也建不出来, 按需站退回成每部都请求 (``params = {"sites": 站名逗号串}``)."""


def _image_fields_failed(metadata: AggregatedMetadata, failures: Collection[str]) -> set[MetadataField]:
    """(fork) 写盘 / 写库没写成的这些网址影响哪些图片字段. 认不出的 (含裁图产物) 按封面 / 海报处理; 海报从封面裁, 封面没写成两个都算."""
    posters, thumbs, trailers = set(metadata.poster_urls), set(metadata.thumb_urls), set(metadata.trailer_urls)
    stills = {url for urls in metadata.extrafanart_urls.values() for url in urls} - posters - thumbs
    cover = set(failures) - stills - trailers
    fields: set[MetadataField] = set()
    if cover:
        fields.add(MetadataField.POSTER_URLS)
    if any(url in thumbs or (url not in posters and not url.startswith("derived:")) for url in cover):
        fields.add(MetadataField.THUMB_URLS)
    if trailers & set(failures):
        fields.add(MetadataField.TRAILER_URLS)
    return fields


def _on_demand_counts(reports: Sequence[Mapping[str, Any]], sites: Sequence[str]) -> dict[str, dict[str, int]]:
    """任务摘要里按需站的触发情况: 请求了的按各触发原因记 1 次, 没触发记 ``not_triggered``, 因别的原因没请求 (没参照 / 没东西可补等) 记那个原因."""
    out: dict[str, dict[str, int]] = {}
    for site in sites:
        entry = next((item for item in reports if item.get("site") == site), None)
        if entry is None:
            continue
        triggers = entry.get("triggers") or []
        if triggers:
            out[site] = {str(t): 1 for t in triggers}
        elif entry.get("reason") == ON_DEMAND_NOT_TRIGGERED:
            out[site] = {"not_triggered": 1}
        elif entry.get("reason"):
            out[site] = {str(entry["reason"]): 1}
    return out


class _AlertSink(Protocol):
    def raise_alert(self, key: str, code: str, severity: Literal["warning", "error"], **params: str) -> bool: ...

    def clear(self, key: str) -> bool: ...

    def items(self) -> Sequence[SystemAlert]: ...


_alert_sink: _AlertSink | None = None


def set_alert_sink(sink: _AlertSink | None) -> None:
    """装配时把系统告警栏 (``app.alerts.AlertBoard``) 交给刮削处理器; 不设置时只写日志."""
    global _alert_sink
    _alert_sink = sink


def alert_sink() -> _AlertSink | None:
    """当前的系统告警栏; 没装配 (测试) 时为 None."""
    return _alert_sink


def year_alias(original: str, bare: str) -> str:
    """同名区分年份的写法 → 别名: 统一成 ``名字（年份）`` (全角括号, ``clean_actor_alias`` 放行, 不会被演员刮削的别名清洗再清掉)."""
    match = re.search(r"((?:19|20)\d{2})", original[len(bare) :]) if original.startswith(bare) else None
    return f"{bare}（{match.group(1)}）" if match else original


_RULE_REVIEW_FIELDS = frozenset(
    str(f) for f in (MetadataField.RELEASE, MetadataField.TITLE, MetadataField.ACTORS, MetadataField.SERIES)
)


_FETCHED: dict[int, dict[str, dict[str, Any]]] = {}
"""(fork) 任务 id → 这次真请求到的快照; 只在因旧值归档写不进而失败时留到重来 (处理器会随设置重建, 故放模块级; 重启丢失即重新请求)."""


def _current_cover(prior: Metadata | None) -> str | None:
    """(fork) 库里现用的封面首张; 本地资源 (手动导入、裁切) 与没有的返回 ``None``."""
    first = next(iter((prior.thumb_urls if prior is not None else None) or []), None)
    return first if first is not None and first.startswith(("http://", "https://")) else None


def _current_poster(prior: Metadata | None) -> str | None:
    """(fork) 库里现用的海报首张; 本地资源 (手动导入、裁切) 与没有的返回 ``None``."""
    first = next(iter((prior.poster_urls if prior is not None else None) or []), None)
    return first if first is not None and first.startswith(("http://", "https://")) else None


def _current_stills(prior: Metadata | None) -> list[str]:
    """(fork) 库里现用的那组剧照 (首组) 的来源站地址."""
    for urls in ((prior.extrafanart_urls if prior is not None else None) or {}).values():
        if remote := [u for u in urls if u.startswith(("http://", "https://"))]:
            return remote
    return []


_PAGE_HELD_REASONS = frozenset(  # (fork, Q336) 资料页类的待审原因: 要取反证缺口记下来
    str(reason)
    for reason in (
        CostarReason.PAGE_UNVERIFIED,
        CostarReason.PAGE_COUNTER,
        CostarReason.PAGE_UNMATCHED,
        CostarReason.PAGE_UNMATCHED_LISTED,
    )
)


def _costar_summary(entry: Mapping[str, Any], gaps: Mapping[str, Sequence[CoverageGap]]) -> str:
    """(fork, Q336) 共演条目的一句依据摘要 (只给还没有依据的新条目 / 状态变了的条目)."""
    name = str(entry.get("name"))
    parts: list[str] = []
    if sources := [str(s) for s in entry.get("sources") or ()]:
        spelled = dict.fromkeys(str(n) for n in (entry.get("written") or {}).values() if n and str(n) != name)
        note = f" (写作「{'、'.join(spelled)}」)" if spelled else ""
        parts.append(f"来源 {'、'.join(sources)} 列出{note}")
    if reason := entry.get("reason"):
        parts.append(f"判定原因 {reason}")
    for gap in gaps.get(name, ()):
        text = (
            f"反证: {gap.site} 资料页作品表 ({gap.low} 至 {gap.high}, {gap.listed_count} 部) "
            f"覆盖本片发行日 {gap.release} 却没有本片"
        )
        if gap.neighbors:
            text += f", 相邻的 {'、'.join(gap.neighbors)} 在表里"
        parts.append(text)
    return f"程序记录: {'; '.join(parts)}" if parts else ""


def _relinks_explained(
    annotate: Callable[[Sequence[CastChange]], Sequence[CastChange]],
) -> Callable[[Sequence[CastChange]], Sequence[CastChange]]:
    """(fork, Q336) 写法没变、只换了连着哪位演员的, 原因是改连接 (解释器按「加人」找来源, 说的不是这回事)."""

    def run(changes: Sequence[CastChange]) -> Sequence[CastChange]:
        out: list[CastChange] = []
        for change in annotate(changes):
            if change.change is ChangeKind.RELINKED and change.person == change.person_before:
                text = render_reason_text(Reason.RELINK, person=change.person, detail="刮削时按名字重新对到演员")
                change = dataclasses.replace(change, reason=Reason.RELINK, reason_text=text, signal=None)
            out.append(change)
        return out

    return run


@dataclasses.dataclass
class _CastRecord:
    """(fork, Q336) 一次写库的演员表记录上下文."""

    summaries: dict[str, str]
    write: CastWrite = dataclasses.field(default_factory=lambda: CastWrite(after=()))
    unexplained: list[str] = dataclasses.field(default_factory=list)

    def recording(
        self, annotate: Callable[[Sequence[CastChange]], Sequence[CastChange]]
    ) -> Callable[[Sequence[CastChange]], Sequence[CastChange]]:
        """解释之后记下对不上原因的人 (解释器抛异常时全部算, 第二层照 ``unexplained`` 写)."""

        def run(changes: Sequence[CastChange]) -> Sequence[CastChange]:
            try:
                out = annotate(changes)
            except Exception:
                self.unexplained.extend(c.person for c in changes)
                raise
            self.unexplained.extend(c.person for c in out if c.reason is Reason.UNEXPLAINED)
            return out

        return run

    def warnings(self) -> list[str]:
        if not self.unexplained:
            return []
        return [f"演员表改动有对不上原因的 (unexplained): {'、'.join(dict.fromkeys(self.unexplained))}"]


def _edition_review(review: NfoFieldReview) -> bool:
    """(fork) 「版次待定」规则行."""
    return review.reason.startswith(f"{RULE_REASON_PREFIX} {RULE_REVIEW_EDITION}")


_ANGLE_WORD = re.compile(r"<[A-Za-z][^<>]{0,30}>")  # (fork, Q528)


NFO_UNREADABLE = "旧 NFO 读不出"
"""(fork) ``_import_legacy_nfo`` 返回的失败原因开头: 读文件出错 / 解析不了."""
NFO_UNPARSABLE = "旧 NFO 无法解析"


class _CostarChecker:
    """(fork, Q563) 共演身份核对, 外加「只有参考站列了」的人要用的参考站演员作品表 (``ReferenceWorksLookup``)."""

    def __init__(
        self,
        check: CheckCostarIdentity,
        repo: Repository,
        factory: CrawlerFactoryLike,
        number: str,
        metadata_id: int | None,
        *,
        online: bool,
    ) -> None:
        self._online = online
        self._check = check
        self._repo = repo
        self._factory = factory
        self._number = number
        self._metadata_id = metadata_id

    async def __call__(self, ids_by_name: Mapping[str, Collection[int]]) -> dict[str, tuple[str, frozenset[str]]]:
        return dict(await self._check(ids_by_name))

    async def reference_works(self, name: str) -> ReferenceWorks | None:
        """在线取作品表并存进第一层; 离线 / 沙盒, 或这次没取到, 用存下来的; 没存过返回 ``None``."""
        works = await self._fetch_works(name) if self._online else None
        if works is None and (store := sources_runtime.get_store()) is not None:
            works = await store.latest_reference_works(
                site_key=SiteName.JAVLIBRARY.value, number=self._number, name=name
            )
        if works is None:
            return None
        names = {name, *(actor.name for actor in await self._repo.get_actors_by_names([name]))}
        numbers = tuple(n for n in works if fold_number(n) != fold_number(self._number))
        independent = await self._repo.costar_independent_listing(numbers, names, exclude_metadata_id=self._metadata_id)
        return ReferenceWorks(numbers, independent)

    async def _fetch_works(self, name: str) -> tuple[str, ...] | None:
        crawler = (await self._factory.get_crawlers([SiteName.JAVLIBRARY])).get(SiteName.JAVLIBRARY)
        if not isinstance(crawler, JavLibraryCrawler):
            return None
        names = {name, *(actor.name for actor in await self._repo.get_actors_by_names([name]))}
        try:
            found = await crawler.star_works(self._number, names)
        except Exception as error:
            current().warning("reference works fetch failed", actor=name, error=str(error))
            return None
        if found is None:
            return None
        if (store := sources_runtime.get_store()) is not None:
            try:
                await store.record_reference_works(
                    site_key=SiteName.JAVLIBRARY.value,
                    number=self._number,
                    name=name,
                    person_id=found.person_id,
                    url=found.url,
                    numbers=found.numbers,
                    complete=found.complete,
                    task_id=get_task_id(),
                )
            except Exception as error:
                current().warning("reference works not stored", actor=name, error=str(error))
        return found.numbers


class ScrapeHandler(TaskHandler[ScrapePayload, ScrapeResult]):
    """不移动库内文件; 库目录落盘由 ORGANIZE 负责."""

    def __init__(
        self,
        repo: Repository,
        factory: CrawlerFactoryLike,
        resource_store: ResourceStore,
        pipeline_config: HotSettings,
        web_client: WebClient | None = None,
        translator: Translator | None = None,
        source_catalog: Sequence[SourceDescriptor] | None = None,
        *,
        adjudicator: ConflictAdjudicator | None = None,
        hot_source: HotSource | None = None,
    ):
        super().__init__(payload_t=ScrapePayload, result_t=ScrapeResult)
        self._hot_source = hot_source
        """注入后, 翻译 / 图片两步各自在开始前经它重取设置与翻译器; 没注入时用下面构造时的那份."""
        self._adjudicator = adjudicator
        self._store_repo = repo
        self._cast_roster = CastRosterCache(repo)  # (fork)
        self._factory = factory
        self._config = pipeline_config
        self._web_client = web_client
        self._resource_store = resource_store
        self._translator = translator
        self._unavailable_streak = 0
        """连续多少部刮削的翻译因服务不可用 (连不上 / 超时 / HTTP 错误) 失败; 一部没出现这类失败就清零."""
        # 调度事实只从来源目录读取: 内置来源的 descriptor 由 profile() 合成, 插件来源由插件声明.
        catalog = source_catalog if source_catalog is not None else builtin_descriptors()
        self._multi_language_sources = frozenset(d.id for d in catalog if SourceTrait.MULTI_LANGUAGE in d.traits)
        self._partial_sources = frozenset(d.id for d in catalog if SourceTrait.NEEDS_PARTIAL in d.traits)
        self._file_hash_sources = frozenset(d.id for d in catalog if SourceTrait.USES_FILE_HASH in d.traits)
        self._rescue_sources = frozenset(d.id for d in catalog if SourceTrait.RESCUE in d.traits)
        # 兜底来源声明的「只补这些字段」; 没声明 (空) 的站可补全部字段.
        # 按需站 (``SiteConfig.on_demand``, 如 javdb) 也声明它能补哪些字段, 不一定带 RESCUE 特性.
        self._rescue_field_limits = {
            d.id: frozenset(MetadataField(name) for name in d.rescue_fields if name in MetadataField._value2member_map_)
            for d in catalog
            if d.rescue_fields
        }

    @property
    def _repo(self) -> Repository:
        """真仓库; 离线重算的沙盒里换成 ``SandboxRepo`` (只读, 这部片的快照来自来源库), 其它任务看到的就是真仓库."""
        sb = current_sandbox()
        return self._store_repo if sb is None else sb.guard(self._store_repo)

    @_repo.setter
    def _repo(self, repo: Repository) -> None:
        self._store_repo = repo

    async def report_progress(self, current: int, total: int, message: str = "") -> None:
        if current_sandbox() is not None:
            return  # 离线重算借用这个处理器算一部片: 进度属于重算任务, 不能写到处理器上挂着的别的任务的回调里
        await super().report_progress(current, total, message)

    def _hot(self) -> HotSettings:
        return self._hot_source.hot() if self._hot_source is not None else self._config

    async def _alert_on_demand_fallback(self, sites: Sequence[str], number: str) -> None:
        """主路由建不出来、按需站退回成每部都请求: 写日志并登记告警 (下一次主路由正常的刮削清掉它)."""
        current().warning("on-demand sites fall back to the main route", number=number, sites=list(sites))
        if _alert_sink is not None and sites:
            _alert_sink.raise_alert(
                ON_DEMAND_FALLBACK_ALERT, ON_DEMAND_FALLBACK_ALERT, "warning", sites=",".join(sites)
            )

    def _current_translator(self) -> Translator | None:
        return self._hot_source.translator() if self._hot_source is not None else self._translator

    def _current_web_client(self) -> WebClient | None:
        return self._hot_source.web_client() if self._hot_source is not None else self._web_client

    @property
    def adjudicator(self) -> ConflictAdjudicator | None:
        """当前热配置下的裁决器; 未启用或缺密钥时为 None."""
        return self._adjudicator

    async def preflight(self, payload: ScrapePayload, created_at: datetime | None) -> TaskResult[ScrapeResult] | None:
        """补抓 (只补一个站, 且点名要重新请求它, 不挂文件) 开跑前: 该站这部片在任务创建之后已有成功的新结果就不再做 (同号重复提交 /
        自动补抓与手动补抓撞车时, 后到的任务不白跑整条管线). 判不出来 (没有创建时间、查询出错) 一律照常跑."""
        if (
            created_at is None
            or payload.media_file_id
            or payload.offline
            or len(payload.only_sites) != 1
            or payload.only_sites[0] not in payload.fresh_sites
        ):
            return None
        site = payload.only_sites[0]
        try:
            fresh = await self._store_repo.list_site_ok_numbers(site, [payload.number], created_at)
        except Exception:
            current().warning(
                "scrape preflight lookup failed, running normally", number=payload.number, site=site, exc_info=True
            )
            return None
        if payload.number.strip().upper() not in fresh:
            return None
        current().info("scrape skipped, site already fetched after task creation", number=payload.number, site=site)
        return TaskResult(
            success=True, result=ScrapeResult(field_sources={}, failed_sites=[], skipped="fresh_result_exists")
        )

    async def handle(self, payload: ScrapePayload) -> TaskResult[ScrapeResult]:
        if payload.backfill and not backfill_run.active(self._hot()):  # (fork) 开关关掉后排着的补问不再发请求
            off = ScrapeResult(field_sources={}, failed_sites=[], skipped="backfill_off")
            return TaskResult(success=True, result=off)
        task_id = get_task_id() or 0
        await self._drop_abandoned_fetched(task_id)  # (fork)
        try:
            # (fork) 缺项补问自己的每天份额; 用户要求重取图片时, 整个任务里取图都不沿用之前没取到的记录
            with backfill_share_scope(payload.daily_share), retry_scope(payload.refetch_images):
                result = await self._handle_scoped(payload)
        except ArchiveWriteError:
            raise  # 快照留着, 重来时用
        except BaseException:
            _FETCHED.pop(task_id, None)
            raise
        _FETCHED.pop(task_id, None)
        return result

    async def _drop_abandoned_fetched(self, current_task: int) -> None:
        """(fork) 留着等重来的快照里, 任务已经不会再跑的 (重试用尽、排队时被取消、手动重试另起新任务) 清掉."""
        for task_id in [key for key in _FETCHED if key != current_task]:
            task = await self._store_repo.get_task(task_id)
            if task is None or task.status not in (TaskStatus.QUEUED, TaskStatus.RUNNING):
                _FETCHED.pop(task_id, None)

    async def _handle_scoped(self, payload: ScrapePayload) -> TaskResult[ScrapeResult]:
        # 裁决上下文: 留存的答复记上文件与任务, 写库后补条目 id; ``readjudicate`` 时不复用留存.
        roster = await self._cast_roster.keys()  # (fork) 「・」连写拆不拆按库里已有演员定 (台账 Q213)
        with (
            ruling_scope(media_file_id=payload.media_file_id, force=payload.readjudicate),
            cast_roster_scope(roster),
            edition_rows_scope(),
            undecided_scope(),
            refetch_deferred_scope(),
        ):
            if payload.offline and offline.current_gate() is None:
                with offline.offline_gate(
                    offline.OfflineGate()
                ):  # 离线刮削: 模型闸门不放行 (重算的沙盒里闸门已由重算任务设好)
                    return await self._handle(payload)
            return await self._handle(payload)

    async def _handle(self, payload: ScrapePayload) -> TaskResult[ScrapeResult]:
        first_rows: list[int] = []  # (fork, Q411) 条目还没建时写下的来源库行, 建好后补归属
        bind_contextvars(number=payload.number)
        sb = (
            current_sandbox()
        )  # 离线重算 (RECOMPUTE) 的沙盒: 为 None 时下面所有 ``sb`` 分支都不走, 行为与没有它时完全一样

        # 聚合 (站点路由、字段语言、旧 NFO 门槛) 与旧 NFO 裁决器同站点工厂一样是处理器构造时那一代, 用 ``_config`` 而不经
        # HotSource (工厂不会随之换代, 混用会让路由与站点实例对不上); 只有翻译与图片两步各自再取最新的.
        start_hot = self._config
        start_translator = self._current_translator()
        content_type = payload.content_type
        progress_total = len(SCALAR_FIELDS) + _PROGRESS_POST_STEPS
        rec = current()
        failure_stamp = datetime.now(UTC)

        file = None
        if payload.media_file_id:
            file = await self._repo.get_media_file(media_id=payload.media_file_id)
        # 同号有多个条目时, 先定下这次刮的是哪一个, 以及要的是哪一部片; 没有兄弟条目时 variant 为空、hint 为 None.
        try:
            ident = await self._identify(payload, file)
        except SiblingSelectionError as exc:
            current().warning("sibling selection failed", error=str(exc))
            return TaskResult(success=False, error=str(exc))
        variant, hint, ambiguous = ident.variant, ident.hint, ident.ambiguous
        if ambiguous:
            return await self._unresolved_siblings(payload, file, variant, sb)

        scope = PartsScope.of(payload)  # (fork) 按部分重刮: 一律用库里的快照, 不看 use_cache 的 metadata
        # 启用 metadata 缓存时读取 raw 快照.
        fetched = _FETCHED.get(get_task_id() or 0, {})  # (fork) 上一次没存进库时刚取到的快照
        use_metadata_cache = CacheKind.metadata in payload.use_cache or scope.active or bool(fetched)
        db_data = await self._repo.get_metadata_by_number(payload.number, variant) if use_metadata_cache else None
        if content_type is ContentType.AMATEUR:  # (fork) 库里快照说明是普通商品的, 这次按有码路由与裁图
            known = db_data or await self._repo.get_metadata_by_number(payload.number, variant)
            if known is not None and retyped(content_type, payload.number, known.raw) is not content_type:
                content_type = ContentType.CENSORED
                payload = payload.model_copy(update={"content_type": content_type})
        if payload.offline and sb is None and db_data is not None:
            db_data = await self._offline_snapshots(
                db_data
            )  # 与离线重算同一份快照 (来源库当前行), 采用结果才与审过的候选一致
        if scope.active and db_data is None:  # (fork) 没有条目就没有快照可复用, 只重做一部分无从谈起
            rec.warning("partial rescrape without an entry", parts=sorted(str(p) for p in scope.parts))
            return TaskResult(success=False, error=f"番号 {payload.number} 还没刮过, 不能只重做一部分, 请整部刮削")
        # 来源追溯的一键重刮: 点名的可疑站不复用库里的快照 (其余站照常用缓存), 强制重新请求.
        cache_raw = (
            {key: snap for key, snap in db_data.raw.items() if key.split(":", 1)[0] not in payload.fresh_sites}
            if db_data is not None and payload.fresh_sites
            else (db_data.raw if db_data is not None else None)
        )
        if fetched and db_data is not None:  # (fork) 只有刚取到的可复用, 除非本来就要用缓存
            kept = cache_raw if CacheKind.metadata in payload.use_cache or scope.active else {}
            cache_raw = {**(kept or {}), **fetched}
        if sb is not None and db_data is None:
            return TaskResult(success=False, error=f"番号 {payload.number} 还没有条目, 无从离线重算")
        if db_data is not None and db_data.raw and sb is None:
            # 有意用 cache_raw (点名重刷的站已排除): 这里记的是「这次当缓存复用了哪些快照」, 点名重刷的站不是复用
            rec.write_raw_cache(cache_raw or {})

        # 校验 content_type 路由; 无资格站点则失败.
        route = start_hot.scraping.content_routes.get(content_type)
        # 设置 nfo_import.auto_on_scrape 开启时, 只要有对应的媒体文件就按旧 NFO 导入流程走,
        # 不依赖载荷标记 (库扫描与重启前已入队的任务载荷里没有它).
        read_legacy_nfo = payload.legacy_nfo or (start_hot.nfo_import.auto_on_scrape and file is not None)
        read_legacy_nfo = read_legacy_nfo and scope.reads_text  # (fork) 只重做图片时不读旧 NFO
        if sb is not None:
            read_legacy_nfo = (
                False  # 沙盒不读磁盘上的旧 NFO: 走库里 raw 里的 ``local_nfo`` 快照比对 (``_import_nfo_snapshot``)
            )
        if read_legacy_nfo and route:
            # 旧 NFO 导入时 NFO 不进字段链, 而是只在网上完全没有值时兜底 (``legacy_nfo.fill_missing``).
            route = [site for site in route if site != SiteName.LOCAL_NFO]
        # 兜底来源 (第三段): 该类型的 rescue_routes, 再接上路由里声明了 RESCUE 特性的站 (去重保序); 它们不进主路由与字段链.
        route = list(route or ())
        # 按需站 (``SiteConfig.on_demand``): 仍留在主路由的原位置 (有库里旧快照就照常参与字段聚合, 但前两段不为它发请求),
        # 第三段按触发条件决定要不要请求新数据; 点名补抓 / 点名重刮的站是用户要它请求, 不按需.
        fetch_sites = set(payload.only_sites)
        if scope.active and scope.images:  # (fork)
            # 图片部分: 库里没有任何封面候选, 或候选一个都没真下到 (全部失效), 只补抓图片字段链上还没有快照的站
            # (有快照的站即使没给图也不再请求, 要补它们由用户点名).
            stored_meta = (
                db_data if db_data is not None else await self._repo.get_metadata_by_number(payload.number, variant)
            )
            if covers_missing(db_data.raw if db_data is not None else None) or await cover_not_obtained(
                self._repo, stored_meta, start_hot.scraping.download_resources
            ):
                stored_raw = stored_meta.raw if stored_meta is not None else None
                fetch_sites |= set(sites_without_snapshot(stored_raw, image_sites(route, content_type, start_hot)))
        # (fork) 用户指定了详情页的站: 当点名的站, 不按需 (见 ``aggregate/pinned.py``)
        pins = await pinned_for_scrape(self._repo, payload.number, variant, db_data, [str(s) for s in route])
        explicit = {*fetch_sites, *payload.fresh_sites, *pins}
        on_demand = [
            str(site)
            for site in route
            if (cfg := start_hot.scraping.site_config.get(str(site))) is not None
            and cfg.on_demand
            and str(site) not in self._rescue_sources
            and str(site) not in explicit
        ]
        moved = self._rescue_sources
        rescue = list(
            dict.fromkeys(
                [
                    *(str(site) for site in start_hot.scraping.rescue_routes.get(content_type, ())),
                    *(str(site) for site in route if str(site) in moved),
                    *on_demand,
                ]
            )
        )
        route = [site for site in route if str(site) not in moved]
        rescue = [site for site in rescue if site in on_demand or site not in {str(s) for s in route}]
        # (fork) 只补抓指定的站 / 按部分重刮: 兜底链原样保留 (没点名的兜底站只读库里的快照, 不请求, 见下面的 ``cache_only_sites``),
        # 这样兜底站补过的字段、自动补的共演与兜底快照的 ``_stale`` 都不会因为这次范围窄而被改写. 点名的兜底站照常按第三段的触发条件请求.
        if sb is not None or payload.offline:
            # 离线 / 沙盒不请求兜底站, 但兜底链照常保留: 它们在库里的快照照常参与聚合 (下面的 ``cache_only_sites`` 让它们只读快照、
            # 不发请求); 整条丢掉会让这些站给过的演员 / 简介 / 实体发售日 / source_urls / external_ids 全部消失 (B10 C1).
            # 按需站只用库里的旧快照 (与没有触发条件时一样), 不登告警.
            rescue = [site for site in rescue if site not in on_demand]
            on_demand = []
        nfo_attempted = read_legacy_nfo and file is not None
        if not route:
            rec.warning("no eligible crawlers for content type", content_type=content_type)
            return TaskResult(success=False, error=f"内容类型 {content_type} 没有可用来源")
        rec.info("scraping started", content_type=str(content_type), crawlers=route)
        rec.update_summary(eligible_sites=[str(s) for s in route])
        if scope.active:  # (fork)
            rec.update_summary(parts=sorted(str(part) for part in scope.parts), fetch_sites=sorted(fetch_sites))

        crawlers = await self._factory.get_crawlers(route)
        if on_demand and not any(name in crawlers for name in route if name not in on_demand):
            # 主路由里除按需站外一个来源也建不出来: 前两段没有任何可比的数据, 按需站不能再等第三段触发, 这次照常当主来源请求.
            rescue = [site for site in rescue if site not in on_demand]
            await self._alert_on_demand_fallback([name for name in on_demand if name in crawlers], payload.number)
            on_demand = []
        elif on_demand and _alert_sink is not None:
            _alert_sink.clear(ON_DEMAND_FALLBACK_ALERT)
        if not crawlers:
            current().warning("no crawlers available", requested=route)
            return TaskResult(success=False, error=f"番号 {payload.number} 没有可用来源")
        # 兜底来源的爬虫另取; 只有 ``rescue_sites`` 里的才会在第三段请求, 主路由与旧 NFO 窄化重聚合都不碰它们.
        rescue_crawlers = (
            {name: c for name, c in (await self._factory.get_crawlers(rescue)).items() if name not in crawlers}
            if rescue
            else {}
        )
        rescue_sites = [name for name in rescue if name in rescue_crawlers or name in on_demand]
        # 这次读旧 NFO 文件的话, 写库前会解开没有用户证据的锁: 取数阶段 (兜底站补哪些字段、要不要补共演) 也按解锁后的锁算,
        # 否则第一次重导解开了锁、这一轮却没补, 第二次重导才补进来 (不幂等).
        releasing: frozenset[str] = frozenset()
        if read_legacy_nfo and file is not None and (rescue_sites or start_hot.scraping.costar_supplement):
            releasing = await self._releasing_locks(payload, variant, db_data)
        rescue_fields = await self._rescue_fields(
            payload.number, variant, rescue_sites, start_hot, db_data, released=releasing
        )
        # 兜底站与它们要补的字段随每部片的 ``fetch plan`` 汇总 (``aggregate/engine.py``) 一起记, 不再单写一条.

        # 共演补充 (Q142): 演员字段锁定时不补人也不记录 (同 ``record_unmask``); 否则带上用户撤回 / 采纳过的名字.
        suppressed_costars: list[str] = []
        approved_costars: list[str] = []
        costar_on = False
        costar_meta_id: int | None = None
        costar_request = bool(rescue_sites) and start_hot.scraping.costar_supplement
        if costar_request or not start_hot.scraping.costar_supplement:
            existing = (
                db_data if db_data is not None else await self._repo.get_metadata_by_number(payload.number, variant)
            )
            costar_on = (
                existing is None
                or str(MetadataField.ACTORS) not in existing.locked_fields
                or str(MetadataField.ACTORS) in releasing
            )
            costar_meta_id = existing.id if existing is not None else None
            if costar_on and existing is not None and existing.id is not None:
                suppressed_costars = await self._repo.revoked_costar_names(existing.id)
                if costar_request:
                    approved_costars = await self._repo.approved_costar_names(existing.id)

        async def check_costar_identity(
            ids_by_name: Mapping[str, Collection[int]],
        ) -> dict[str, tuple[str, frozenset[str]]]:
            checked = await self._repo.costar_identity_check(
                ids_by_name, payload.number, exclude_metadata_id=costar_meta_id
            )
            if costar_meta_id is not None:  # (fork) 拆分记录: 本片拆走过的那一位, 来源再写这个名字当身份存疑
                for name in (await self._repo.costar_split_names(costar_meta_id)) & set(ids_by_name):
                    checked[name] = (CostarIdentity.SUSPECT.value, frozenset())
            for name in await self._repo.costar_male_names(list(ids_by_name)):  # (fork) 别的影片里有明确男优证据的不收
                checked[name] = (CostarIdentity.MALE.value, frozenset())
            return checked

        checker = _CostarChecker(  # (fork, Q563)
            check_costar_identity,
            self._repo,
            self._factory,
            payload.number,
            costar_meta_id,
            online=sb is None and not payload.offline,  # 离线重算 / 沙盒不请求
        )

        if payload.legacy_nfo and file is None:
            return TaskResult(success=False, error="旧 NFO 导入需要视频文件")

        # 仅当本次可用来源声明需要指纹时计算 oshash.
        file_hash = file.oshash if file else None
        if (
            sb is None
            and file is not None
            and file_hash is None
            and any(name in self._file_hash_sources for name in crawlers)
        ):
            file_hash = await ensure_oshash(self._repo, file)

        # 文件实际总时长 (多段 CD 取合计; 没读过或缺一段为 None): 旧 NFO 的文件时长判据与来源按片长挑同号异片都用它.
        copy_seconds = await self._repo.copy_duration(file.id) if file is not None and file.id is not None else None
        # 按条目重刮不带文件: 改用条目已绑定的文件 (时长喂给来源挑同号异片, 身份待审也记在它上面). 只借时长与待审,
        # 路径 / 指纹 / 旧 NFO 仍只在载荷带文件时才用.
        bound = file if file is not None else (None if ambiguous else await self._bound_file(payload.number, variant))
        if file is None and bound is not None and bound.id is not None:
            copy_seconds = await self._repo.copy_duration(bound.id)
        # (fork) 库里这部片 (同号同 variant) 已核实的 content_id: 来源在同号多条商品里先选它, 先于年份线索 / 片长挑片
        # 只在读库里缓存时给 (强制重刮 / 拆分后重刮是要重新挑, 不带偏好)
        preferred_ids = (
            await library_preferred_ids(
                self._repo,
                db_data,
                sites=crawlers,
                fresh_sites=payload.fresh_sites,
                hint=hint,
                bound=bound,
                copy_seconds=copy_seconds,
                video_info=start_hot.video_info,
                pinned=pins,
            )
            if use_metadata_cache and db_data is not None and sb is None and not ambiguous
            else {}
        )
        q = SearchQuery(
            payload.number,
            file.path if file else None,
            file_hash,
            payload.content_type,
            hint=hint,
            preferred_ids=preferred_ids or None,
            file_duration=FileDuration(
                copy_seconds,
                start_hot.video_info.duration_tolerance_percent,
                start_hot.video_info.duration_tolerance_minutes,
            )
            if copy_seconds
            else None,
            file_height=(bound.video_height if bound is not None else None),  # (fork) 版次判定
            bound_file_path=(bound.path if bound is not None else None),  # (fork) 版次判定看文件名里的特典标记
        )

        # 用户文件的证据 (用户手改锁定的值 / 放行记录 / 文件时长; 旧 NFO 不是证据): 先于站与站之间的身份核对, 只回答「哪些站是这部片」.
        witness = (
            None
            if ambiguous
            else await build_file_witness(
                self._repo,
                number=payload.number,
                variant=variant,
                bound=bound,
                copy_seconds=copy_seconds,
                duration_percent=start_hot.video_info.duration_tolerance_percent,
                duration_minutes=start_hot.video_info.duration_tolerance_minutes,
                tag_rules=[self._config.nfo.tags, NfoConfig().tags],
                allow_disk=sb is None,  # 沙盒不读 NAS 上的旧 NFO 文件
            )
        )

        # 首选来源适用的字段: 本类型的首选来源排在全局 field_priority 之前 (与 route 求交、受黑名单剔除都在 compile_priority 里).
        field_priority = compile_priority(
            route,
            anchor_priority(
                start_hot.scraping.field_priority,
                start_hot.scraping.preferred_sites.get(content_type, []),
                start_hot.scraping.preferred_fields,
            ),
            start_hot.scraping.field_blacklist,
        )
        field_language = start_hot.scraping.field_language

        await self.report_progress(0, progress_total, "fetch")

        async def _on_fetch_progress(current: int, _total: int, message: str = "") -> None:
            # aggregate 上报的 current 是已满足标量字段数; 分母由 handler 统一为含后续步骤的 total.
            await self.report_progress(current, progress_total, message)

        # 出站: 执行获取图 (execute_graph), 声明依赖的来源在第二段; 按 use_cache 复用 raw 快照.
        # 只补抓指定的站: 其余站只用库里的快照 (见 ``cache_only_sites``).
        only = {str(site) for site in fetch_sites}
        limited = (
            bool(payload.only_sites) or scope.active or sb is not None or payload.offline
        )  # (fork) 离线: 所有站只用缓存
        unasked_sites = [str(site) for site in route if str(site) not in only] if limited else []  # (fork, Q329)
        # 没发请求的站 (只补抓别的站 / 登录熔断跳过) 的旧快照: 不论是否用缓存, 都从库里取来参与聚合.
        stored = db_data if db_data is not None else await self._repo.get_metadata_by_number(payload.number, variant)

        aggregate_rescue_fields = rescue_fields  # 闭包里取这一刻的类型 (后面会改写 rescue_fields)
        released = stored.release if stored is not None else None
        remembered = await remembered_misses(payload, released)  # (fork) 「查无」记忆

        census = await self._series_census()  # (fork)
        if census.unavailable:  # (fork) 记进任务结果, 之后可以重刮
            task_issues.warn("系列库内统计没读到", payload.number, "官方没给的系列这次没核对")
            stored_series_source = (
                str((stored.field_sources or {}).get(str(MetadataField.SERIES)) or "") if stored else ""
            )
            census = dataclasses.replace(
                census, keeps_stored=bool(stored and stored.series and stored_series_source != NFO_SOURCE)
            )
        # (fork) 拆人认定的混页: 只凭它的署名, 不在拆开另一半的片上添人, 也不新建演员
        mixed_credits = await self._repo.get_blocked_mixed_credits(stored.id if stored is not None else None)
        split_pairs = await self._repo.get_split_pairs(stored.id if stored is not None else None)  # (fork)

        def _wanted_page(found: SeriesCensus, number: str, series: str, title: str) -> bool:
            return found.needs_series_page(series, number, [title])

        wanted_page = None if census.unavailable else partial(_wanted_page, census)  # (fork) 读不到库内统计时不多发请求
        series_page_failed: dict[str, SourceError] = {}

        async def _aggregate(rejudge: bool, *, void_witness: bool = False) -> AggregateResult:
            with (
                series_page_wanted(
                    wanted_page, series_page_failed, stored_series_works(stored.raw if stored is not None else None)
                ),  # (fork) 清单 A-21
                cache_only_sites(
                    [str(name) for name in (*crawlers, *rescue_crawlers) if str(name) not in only] if limited else ()
                ),
                frozen_snapshots(stored.raw if stored is not None else None),
                asked_rescue_sites(payload.only_sites if payload.ask_named else ()),  # (fork)
                rejudge_identity_marks(rejudge),
                void_witness_marks(void_witness),  # (fork)
                known_misses_scope(remembered),  # (fork)
                fresh_sites([str(name) for name in payload.fresh_sites], hint_from_dict(payload.fresh_hint)),
                pinned_urls(pins),  # (fork)
                title_noise_patterns(start_hot.scraping.title_noise_patterns),
                avwiki_alt_slug(start_hot.scraping.avwiki_alt_slug),  # (fork)
            ):
                return await aggregate(
                    q,
                    {**crawlers, **rescue_crawlers},
                    field_priority,
                    field_language,
                    # 点名重刮的站: 旧快照也传进去, 只在这次请求失败时退回 (见 aggregate 的 fresh_sites 说明), 成功就换成新的
                    db_data.raw if db_data is not None and payload.fresh_sites else cache_raw,
                    on_progress=_on_fetch_progress,
                    multi_lang_sites=self._multi_language_sources,
                    deferred_sites=frozenset(name for name in crawlers if name in self._partial_sources),
                    load_rules=self._load_rules,
                    maker_lexicon=await self._maker_lexicon(),  # (fork)
                    series_census=census,  # (fork)
                    mixed_credits=mixed_credits,  # (fork)
                    split_pairs=split_pairs,  # (fork)
                    edition_tolerance=EditionTolerance.from_settings(start_hot.video_info),  # (fork)
                    rescue_sites=rescue_sites,
                    rescue_fields=aggregate_rescue_fields,
                    load_actor_identity=partial(
                        self._load_actor_identity, exclude_metadata_id=costar_meta_id, number=payload.number
                    ),
                    load_cast_pages=partial(self._repo.get_film_page_people, payload.number),  # (fork)
                    load_source_cast=partial(self._repo.get_compilation_source_cast, payload.number),  # (fork, Q340)
                    costar_supplement=costar_on and costar_request,
                    costar_narrow=start_hot.scraping.costar_gap_narrow,  # (fork) 共演缺口触发的第三段少走一次
                    costar_record=costar_on,
                    suppressed_costars=suppressed_costars,
                    official_cast_min_groups=start_hot.actor_scraping.identity_official_extra_min_groups,
                    approved_costars=approved_costars,
                    check_costar_identity=checker,
                    witness=witness,
                    on_demand_sites=on_demand,
                    on_demand_late_sites=[  # (fork) 第三段第二轮的按需站 (``SiteConfig.on_demand_late``)
                        name
                        for name in on_demand
                        if (cfg := start_hot.scraping.site_config.get(name)) is not None and cfg.on_demand_late
                    ],
                )

        rejudge_on = sb is not None or payload.offline
        result = await _aggregate(rejudge_on)
        rejudge_conflict: list[str] = []
        # 有意用 cache_raw (点名重刷的站已排除): 重判冲突只看这次当缓存复用的快照, 点名重刷的站不是复用
        if rejudge_on and (rejudge_conflict := self._rejudge_conflict(result, cache_raw or {})):
            # 重判把作品身份字段的来源换成了原本被排除 / 搁置的站, 或重判后见证失信而旧标记带硬维度冲突: 不采信重判, 沿用旧标记重算
            # (重算结果标「身份重判冲突」留痕). (fork) 沿用的只是站与站之间核对得出的旧标记 (旧 NFO 证人标记照样作废), 这份结果没用到重判,
            # 采用照常 (与身份无关的修正不再卡住); 离线采用会走到同一分支, 结果一致.
            current().warning("identity rejudge conflicts with the old marks, keeping them", reasons=rejudge_conflict)
            result = await _aggregate(False, void_witness=True)
        # 第一层观测收集器 (任务级): 主聚合、旧 NFO 兜底、窄化 / 试判重聚合的观测与尝试都追加进来, 聚合全部做完后一次写入来源库.
        collector = ObservationCollector()
        collector.absorb(result)
        adopted_costars = await self._adopted_costars(payload.number, variant, db_data)
        result.adopted_costars = list(adopted_costars)

        snapshot_import: SnapshotImport | None = None
        try:
            if hint is not None and not result.raw and file is not None and not read_legacy_nfo:
                # 同号有兄弟条目, 而没有任何站点给出这一部片: 用文件旁的旧 NFO 作数据来源, 不算失败.
                result = await self._fallback_local_nfo(q, result, field_language, collector)
                result.adopted_costars = list(adopted_costars)

            # 站点结果已由引擎 _fetch_one 逐条上报到 summary.outcomes; 这里只记录调度顺序.
            rec.update_summary(sites_queried=list(result.sites_queried))
            if on_demand:
                rec.update_summary(
                    on_demand_triggers=_on_demand_counts(
                        result.rescue_report, [name for name in on_demand if name in crawlers]
                    )
                )

            legacy: tuple[LegacyNfoSummary, ImportOutcome] | None = None
            legacy_failure: str | None = None
            if read_legacy_nfo and file is not None:
                assert file.id is not None
                # (fork, A1) 旧 NFO 不参与身份判断 (用户 2026-12-19): 不再用它试判 held、不再按它窄化站点; 导入只补网上没有的值 / 比对字段.
                imported: tuple[LegacyNfoSummary, ImportOutcome] | str = await self._import_legacy_nfo(
                    payload.number,
                    file.path,
                    result,
                    collector=collector,
                )
                if isinstance(imported, str):
                    # 自动读取只是顺带: 没有 / 读不了旧 NFO 时按普通刮削处理, 失败原因不进错误信息.
                    legacy_failure = imported if payload.legacy_nfo else None
                    # (fork, Q580) 用户点名要导入而 NFO 读不出: 刮削成功时任务上也要说出来.
                    if legacy_failure is not None and imported.startswith((NFO_UNREADABLE, NFO_UNPARSABLE)):
                        result.warnings.append(f"旧 NFO 读不出, 已按普通刮削 ({imported})")
                else:
                    legacy = imported
            if legacy is None and not ambiguous and result.raw and NFO_SOURCE not in result.raw and scope.reads_text:
                # 这次没读到旧 NFO 文件 (没带文件、没开自动读取、读不到): 旧 NFO 仍是排在最后的第一层来源,
                # 用库里存的快照走同一套比对, 网上没有的值与已判过的冲突不因这次没读文件而丢掉.
                snapshot_import = await self._import_nfo_snapshot(payload.number, variant, result)
        finally:
            # 第一层 (来源库): 聚合全部做完 (主聚合 / 兜底 / 窄化 / 试判), 在任何提前返回、翻译、取图、写库之前写 (全部站失败也记尝试).
            # 兜底 / 旧 NFO 导入 / 试判途中出异常或被取消时, 已收集的观测与尝试也照写 (shield: 取消时写入不被打断).
            # 在进入第二层 lineage_write 的范围之前, 不进它的事务; 顺序仍是第一层 -> 第二层 -> 主库.
            if sb is None:
                source_hashes = await asyncio.shield(self._record_sources(collector, payload, variant, first_rows))
            else:
                source_hashes = {}
                sb.block("record_sources")

        # 特典版: 文件比标称长, 有特典版的证据 (文件名 / 镜像里确有特典版; 旧 NFO 不算), 而没有来源给出片长吻合的特典版商品 (商品已下架一类):
        # 片长改写文件实测分钟数 (记来源 ``file_measured``), 不进「片长不符」待审; 只是更长、没有证据的照旧进待审.
        apply_unfound_special_edition(
            result,
            q,
            bound.path if bound is not None else q.file_path,
            payload.number,
        )

        # 标量可以全空: 只要有来源返回结果, 海报 / 评分 / external_id 仍可入库.
        # (fork, Q594) 强制刷新时拿到的全是退回的旧快照 = 这次一个站也没取到: 与没有快照时一样记失败, 库里原值不动.
        nothing_new = (
            db_data is None
            and stored is not None
            and sb is None
            and bool(result.stale_fallback_keys)
            and {*result.raw, *result.identity_raw} <= set(result.stale_fallback_keys)
        )
        if nothing_new or (not result.raw and not result.identity_raw):
            current().warning("no data found from any source", failed_sites=result.failed_sites)
            # 全部失败也不能让库里的旧快照没有交代: 条目已存在时给它们标 _stale (只写 raw 一列).
            if sb is None:
                await self._repo.mark_raw_stale(
                    payload.number,
                    variant=variant,
                    plan=self._stale_plan(
                        result,
                        route,
                        rescue,
                        ambiguous,
                        failure_stamp,
                        nfo_attempted=nfo_attempted,
                        cache_only=unasked_sites,
                    ),
                )
            else:
                sb.block("mark_raw_stale")
                sb.online_not_found = True
            # 失败也要能回答"为什么刮不到": 站点明细随失败结果落库.
            found = site_failures.classify(current().site_outcomes(), skip=result.rescue_sources)  # (fork)
            plan = None if sb is not None else site_failures.scrape_retry(payload, found, partial=False)  # (fork)
            return TaskResult(
                success=False,
                no_retry=plan is None,
                error=site_failures.scrape_message(payload.number, found, f"未找到 {payload.number} 的元数据")
                + ("; 同号有多个条目, 无法确定这是哪一部片, 需要指定这部片的年份" if ambiguous else "")
                + (f"; {legacy_failure}" if legacy_failure is not None else ""),
                retry=plan,
                result=ScrapeResult(
                    field_sources=result.field_sources,
                    failed_sites=list(result.failed_sites),
                    outcomes=current().site_outcomes(),
                    skipped_by_prefix=list(result.skipped_by_prefix),
                    fallback_sites=list(result.fallback_sites),
                    fallback_hits=list(result.fallback_hits),
                    rescue_sources=list(result.rescue_sources),
                    rescue_accepted=list(result.rescue_accepted),
                    rescue_report=[RescueSiteReport.model_validate(i) for i in result.rescue_report],
                    rescue_fields=dict(result.rescue_fields),
                    rescue_notes=[RescueNote.model_validate(i) for i in result.rescue_notes],
                    pages_missing_sites=collector.pages_missing_sites,
                ),
            )

        # 带旧 NFO 的刮削: 旧 NFO 只是排在最后的第一层来源, 导入不加锁, 只有用户加的锁算数. 库里范围内 (重导限定了字段时只算这些) 仍锁着的字段,
        # 没有用户证据 (界面设锁 / 手改写入 / 选来源保持锁定 / 人工判定) 的锁, 写库前解开, 让按当前规则算出的值写得进去;
        # 有证据的保持锁定, 库值与原判定记录都不动.
        held_by_lock: set[MetadataField] = set()
        preserved_by_scope: set[MetadataField] = set()
        released_locks: dict[MetadataField, LockSnapshot] = {}
        locked_now: set[str] = set()
        prior = await self._repo.get_metadata_by_number(payload.number, variant)
        if prior is not None and prior.id is not None:
            locked_now = set(prior.locked_fields or [])
        if legacy is not None and prior is not None and prior.id is not None and locked_now:
            prior_rows, _ = await self._repo.list_nfo_reviews(metadata_id=prior.id, limit=1000)
            in_scope = set(RECONCILE_FIELDS)
            narrowed = bool(payload.reimport_reset and payload.reimport_fields)
            if narrowed:
                # 指定了重导字段: 范围外的字段锁、值、审核行原样保留 (只留旧行, 不插新行, 也不改 reason); 不认识的锁名跳过.
                in_scope = set(payload.reimport_fields) & set(RECONCILE_FIELDS)
            if scope.active:  # (fork) 按部分重刮: 范围外的字段 (值保持现值) 它们的锁与审核行也不动
                in_scope &= set(scope.fields)
            if narrowed or scope.active:
                preserved_by_scope = {
                    field for field in map(_lock_field, locked_now) if field is not None and field not in in_scope
                }
            released, held_now = plan_lock_release(prior, [row.review for row in prior_rows], in_scope)
            held_by_lock = held_now
            released_locks = released
            locked_now -= {str(f) for f in released}
            if released or held_by_lock:
                current().info(
                    "legacy import locks",
                    metadata_id=prior.id,
                    released=sorted(map(str, released)),
                    kept=sorted(map(str, held_by_lock)),
                )

        # 还原来源站打码的字词: 旧 NFO 兜底之后、翻译之前, 译文因此按还原后的原文出. 人工判定 (第二层) 优先.
        text_decisions, tag_decisions = decisions_by_field(
            await self._repo.list_unmask_decisions(prior.id)
            if scope.reads_text and start_hot.unmask.enabled and prior is not None and prior.id is not None
            else []
        )
        unmasked: list[FieldUnmask] = []
        restored_tags: TagRestore | None = None
        if scope.reads_text:  # (fork) 只重做图片时文本字段不动, 还原打码字词与它的记录都不碰
            unmasked = self._unmask(result, start_hot, text_decisions, await self._series_catalog_name(result.raw))
            unmasked = await self._word_unmask(result, unmasked)  # (fork) 全库同一打码的人工判定
            fresh_unmask = unmasked  # (fork) 沿用库里填字之前的判定
            unmasked = await self._keep_filled(result, unmasked, prior.id if prior is not None else None)
            unmasked = self._swap_masked_sources(
                result,
                unmasked,
                field_priority,
                field_language,
                start_hot,
                locked=locked_now,
                decisions=text_decisions,
            )
            unmasked = await self._llm_unmask(
                result,
                unmasked,
                start_hot,
                payload.number,
                prior.id if prior is not None else None,
                fresh_unmask,
            )
            restored_tags = await self._restore_tags(result, start_hot, tag_decisions)
        # 旧 NFO 演员筛选的说明 (去掉了谁 / 没有站给名单) 进第二层 steps; 锁着的字段值不是这次取的, 不并入.
        imported_outcome = (
            legacy[1]
            if legacy is not None
            else snapshot_import.outcome
            if snapshot_import is not None and snapshot_import.outcome is not None
            else None
        )
        if imported_outcome is not None:
            for note_field, notes in imported_outcome.field_notes.items():
                if note_field not in locked_now:
                    result.field_notes.setdefault(note_field, []).extend(notes)

        self._mark_actors_unknown(result, locked_now)
        if sb is None and not payload.offline:  # 会写演员别名 / 待审: 离线重算的沙盒里不做; 离线采用等闸门判定之后再做
            await self._record_year_namesakes(result, payload.number)

        # 获取结束: 进度分子对齐标量字段数, 其后为物化与持久化.
        await self.report_progress(len(SCALAR_FIELDS), progress_total, "fetch")

        # 翻译文本字段; 失败不阻断刮削.
        # 翻译步开始前重取设置与翻译器; 来历记这一步实际用的那份.
        translate_hot = self._hot()
        translator = self._current_translator()
        log_hot_change(
            "translate",
            start_hot,
            translate_hot,
            TRANSLATE_SCOPES,
            object_replaced=translator is not start_translator,
            number=payload.number,
        )
        translation_failed: list[str] = []
        translation_failures: list[TranslationFailure] = []
        plot_kept_terms: list[str] = []
        prior_records = await self._prior_translations(prior)
        # 这部片的简介在第二层有过任何译文记录 (含已被取代的): 有就不立基线, 库里的简介可能是旧原文的译文.
        plot_history = any(name == str(MetadataField.PLOT) for name, _ in prior_records) or (
            str(MetadataField.PLOT) in await self._translation_history(prior)
        )
        # (fork) 来源快照里的原文带着现在会去掉的套话: 库里的简介是按带套话的原文译的 (译文里也有那句声明), 同样不立基线
        plot_history = plot_history or _source_had_boilerplate(prior)
        # (fork) 这次写不进去的字段 (用户锁定、按部分重刮的范围外): 原文不发给模型, 已有的译文记录原样保留
        unwritten = {*locked_now, *(str(f) for f in (*held_by_lock, *preserved_by_scope, *scope.keep_fields))}
        with (
            collect_failures() as recorder,
            translation_log() as translation_events,
            prior_translations(prior_records),
            translating_for(payload.number),  # (fork)
        ):
            if translator is not None and scope.translates:  # (fork)
                translation_failed = await self._translate_metadata(
                    result.metadata,
                    translate_hot.scraping.field_language,
                    CacheKind.trans in payload.use_cache,
                    translator=translator,
                    hot=translate_hot,
                    existing_plot=await self._existing_plot(
                        payload.number,
                        variant,
                        barred={str(item["site"]) for item in (*result.excluded_sources, *result.held_sources)},
                    ),
                    kept_terms_out=plot_kept_terms,
                    plot_has_record=plot_history,
                    plot_source=(prior.field_sources or {}).get(str(MetadataField.PLOT)) if prior is not None else None,
                    prior_plots=_prior_plots(prior),
                    source_plot=_source_plot(prior),
                    plot_records=_plot_records(prior_records),
                    voided_plots=await self._voided_plots(prior),  # (fork)
                    retried=payload.translation_retry,  # (fork)
                    skip=unwritten,
                    signed=source_credits(result.raw, result.field_sources.get(str(MetadataField.PLOT))),  # (fork)
                )
            # 标签的生成型丢弃与类别收敛不依赖翻译; 剩余标签的翻译只在有翻译器且开了标签翻译时做.
            if (
                scope.translates
                and result.metadata.tags
                and await self._canonicalize_tags(
                    result.metadata,
                    translate_hot,
                    None if str(MetadataField.TAGS) in unwritten else translator,  # (fork)
                    CacheKind.trans in payload.use_cache or payload.translation_retry > 0,
                    result.raw,
                    tag_chain=field_priority[MetadataField.TAGS],  # (fork)
                )
            ):
                translation_failed.append(str(MetadataField.TAGS))
            # (fork) 换站记在 ``metadata.field_sources`` 上; 用过旧 NFO 快照兜底后它与写库用的 ``result.field_sources`` 不是同一个对象.
            if (tags_source := result.metadata.field_sources.get(str(MetadataField.TAGS))) is not None:
                result.field_sources[str(MetadataField.TAGS)] = tags_source
        if translator is not None and scope.translates:
            translation_failures = summarize_translation_failures(translation_failed, recorder.failures)
            if sb is None and not payload.offline:
                self._note_translation_health(
                    translation_failures, succeeded=recorder.successes > 0, number=payload.number
                )
            elif sb is not None:
                sb.block("note_translation_health")

        # (fork) 简介译文不合格的排到队尾重译 (``translation_retry``); 只读缓存 (离线) 时没问过模型, 简介锁着或不在范围内时重译也写不进去, 都不算
        retryable = (
            translator is not None
            and scope.translates
            and not offline.blocking()
            and str(MetadataField.PLOT) not in unwritten
        )
        plot_result = plot_outcome(recorder, translation_failed) if retryable else None

        # (fork) AI 破解片的标签: 在类别收敛之后加, 模型名不会被拿去翻译或送待审
        if scope.reads_text:
            crack_tags = await apply_crack_tags(self._repo, result.metadata, prior, file, start_hot.cloud115)
            if sb is None and not payload.offline:
                await save_crack_tags(self._repo, crack_tags)
            await apply_compilation_tag(self._repo, result.metadata, prior)  # (fork)

        # 简介里合法保留的原文词 (译不好就保留) 记进取值留痕, 核对工具据此不把它们当漏译; 简介锁着时库里原值不换, 不记.
        plot_name = str(MetadataField.PLOT)
        if plot_kept_terms and plot_name not in (locked_now | {str(f) for f in (*held_by_lock, *preserved_by_scope)}):
            notes = result.field_notes.setdefault(plot_name, [])
            notes.extend(f"{KEPT_NOTE_PREFIX}{t}" for t in plot_kept_terms)
            if isinstance(translator, OverviewTranslator):
                # (fork) 简介是备用型号译的就记备用
                # (fork) 只看落库的那一份译文是谁答的: 备用答了又被拒掉的不算
                adopted = next(
                    (
                        e
                        for e in reversed(translation_events)
                        if e.field is MetadataField.PLOT and (e.stored or e.output) == result.metadata.plot
                    ),
                    None,
                )
                answered = adopted.model if adopted is not None and adopted.fallback_from else translator.model_name
                notes.append(f"{MODEL_NOTE_PREFIX}{answered}")

        # (fork) 网上来源一个都没给值的字段保持库里现值 (旧 NFO 不供值, 也不因此清空库里已有的值); 放在翻译之后, 库里的译文不再进翻译.
        # 字段链是 defaultdict (没单独配置的字段用路由), 先按字段取出来.
        unsupplied_kept = _unsupplied_kept_fields(
            result,
            prior,
            {field: field_priority[field] for field in UNSUPPLIED_KEEP_FIELDS},
            skip=locked_now | {str(f) for f in (*held_by_lock, *preserved_by_scope, *scope.keep_fields)},
        )
        # (fork) 库内系列统计读取失败: 核对不了第三方系列, 已有条目的系列保持库里现值 (不清空、不换)
        if census.unavailable and _keep_stored_series(
            result, prior, skip=locked_now | {str(f) for f in (*held_by_lock, *preserved_by_scope, *scope.keep_fields)}
        ):
            unsupplied_kept.append(MetadataField.SERIES)

        # 离线采用 (不允许调模型): 要调模型才算得出来的字段 (译文缓存 / 留存答复里没有) 保留库里现值 —— 不清空、也不写没译的原文, 其余字段照常写入.
        # 判断放在任何写库之前 (解锁、翻译健康记录、标签收敛登记都在它之后或被跳过).
        model_kept: frozenset[MetadataField] = frozenset()
        model_kept_links = False
        kept_for_model: list[str] = []
        if sb is None and payload.offline and (gate := offline.current_gate()) is not None and gate.needs_model:
            model_kept, model_kept_links = keep_for_model(gate.needs_model)
            kept_for_model = sorted(
                {*map(str, model_kept), *(("external_ids", "source_urls") if model_kept_links else ())}
            )
            current().info(
                "offline adopt keeps stored values for fields that need the model",
                number=payload.number,
                fields=kept_for_model,
                steps=list(gate.needs_model),
            )
        # 离线采用不联网: 图片字段 (海报 / 封面 / 预告片 / 剧照) 的地址与文件保持库里现值, 不物化、不核对封面;
        # 图片的变化由以后「重挑海报」(先用缓存, parts=images) 单独处理.
        offline_kept: frozenset[MetadataField] = IMAGE_FIELDS if sb is None and payload.offline else frozenset()
        kept_offline = sorted(map(str, offline_kept))
        adopt_kept = model_kept | offline_kept  # 写库时保持库里现值的字段 (需要模型的 + 离线不联网的)
        # (fork) 保持库里现值的简介 (取自旧 NFO / 网上没给值) 也按现行规则去宣传套话: 去过的库里值照写, 不再整列保持.
        plot_cleaned = _clean_kept_plot(
            result,
            prior,
            {*_legacy_nfo_fields(result.field_sources), *unsupplied_kept}
            - adopt_kept
            - set(scope.keep_fields)
            - held_by_lock
            - preserved_by_scope
            - {f for f in map(_lock_field, locked_now) if f is not None},
        )
        if plot_cleaned:
            unsupplied_kept = [f for f in unsupplied_kept if f is not MetadataField.PLOT]
        if sb is None and payload.offline and MetadataField.ACTORS not in model_kept:
            await self._record_year_namesakes(result, payload.number)  # 会写演员别名 / 待审: 离线采用放在闸门判定之后做

        # 旧版本留下的锁会让规则算出的新值写不进去: 先解开确认是旧译文留下的锁.
        if scope.translates:  # (fork)
            if sb is not None:
                sb.block("release_stale_locks")
            elif model_kept:
                pass  # 离线采用有字段保留原值: 不改任何锁 (解锁是为了让新译文写得进去, 这次没有新译文)
            else:
                await self._release_stale_locks(
                    payload.number,
                    variant,
                    result.metadata,
                    translate_hot.scraping.field_language,
                    translator,
                    scope=set(map(str, payload.reimport_fields))
                    if payload.reimport_reset and payload.reimport_fields
                    else None,
                )

        carry_preview_mark(
            result.raw, prior.raw if prior is not None else None
        )  # (fork) javdb 预告的「问过」记忆跨刮削
        # (fork) 快照与合集识别补查里的 DUGA 大封面: 库里的快照也算 (avbase 是兜底站, 这次不一定请求), 联网与离线算出的一样
        snapshots = {**((prior.raw or {}) if prior is not None else {}), **result.raw, **result.identity_raw}
        result.metadata.duga_covers = list(
            dict.fromkeys(
                [*duga_covers(snapshots), *await stored_covers(self._resource_store.data_dir, payload.number)]
            )
        )
        if result.metadata.duga_covers:  # 库里正在用的也要认得出, 所以不等换上才记
            sources = result.metadata.item_sources.setdefault("thumb_urls", {})
            sources.update(dict.fromkeys(result.metadata.duga_covers, DUGA_SOURCE))

        if sb is not None:
            # 离线重算到此为止: 值已按当前规则与快照算出, 把它们交给重算任务去和库里比; 不物化图片、不写库、不写第二层、不排后续任务.
            sb.block("materialize_images")
            sb.block("upsert_metadata")
            sb.block("lineage_record")
            sb.block("followups")
            sb.outcome = SandboxOutcome(
                metadata=result.metadata,
                field_sources=dict(result.field_sources),
                item_sources={name: dict(items) for name, items in result.metadata.item_sources.items()},
                excluded=list(result.excluded_sources),
                held=list(result.held_sources),
                disputed=list(result.identity_disputes),
                demoted=list(result.demoted_sources),
                witness=dict(result.witness) if result.witness is not None else None,
                translation_events=list(translation_events),
                nfo=_nfo_summary(snapshot_import),
                locked_fields=sorted(locked_now | {str(f) for f in (*held_by_lock, *preserved_by_scope)}),
                failed_sites=list(result.failed_sites),
                rescue_report=[dict(i) for i in result.rescue_report],
                rescue_accepted=list(result.rescue_accepted),
                rescue_fields={k: list(v) for k, v in result.rescue_fields.items()},
                agreed_cast=[list(names) for names in result.agreed_cast],  # (fork)
                remaster_dropped=list(result.remaster_dropped),  # (fork, Q559)
                costars=[dict(e) for e in result.costars],  # (fork)
                costar_record=costar_on,  # (fork)
                aggregate_result=result,  # (fork, Q336)
                approved_costars=list(approved_costars),  # (fork, Q336)
                revoked_costars=list(suppressed_costars),  # (fork, Q336)
                same_number=same_number_states(
                    sb.raw, current_undecided(), current_refetch_deferred(), current_refetch_hints()
                ),
                unmask_review=unmask_review_of(unmasked),
                field_notes={k: list(v) for k, v in result.field_notes.items()},
                unmask_spans=unmask_spans_of(unmasked),
                not_aggregated=self._not_aggregated(sb.raw, result, rejudged=rejudge_on and not rejudge_conflict),
                rejudge_conflict=list(rejudge_conflict),
                voided_witness_marks=(
                    self._voided_witness_marks(
                        cache_raw or {},
                        {*result.raw, *result.identity_raw, *self._witness_free_marks(cache_raw or {}, result)},
                    )
                    if rejudge_on
                    else []
                ),
                tag_glyph_target=translate_hot.tag_glyph_target() if translator is not None else None,
                written_raw={  # (fork) 与下面真写库的 raw 同一口径
                    **sb.raw,
                    **self._carry_released(
                        {
                            **{
                                key: snap
                                for key, snap in result.raw.items()
                                if not (snapshot_import is not None and key == NFO_SOURCE)
                            },
                            **result.identity_raw,
                        },
                        prior,
                    ),
                },
                plot_outcome=plot_result,
            )
            return TaskResult(success=True)

        # 物化到 Resource; 失败保留原始 URL.
        poster_out = result.metadata.poster_urls
        thumb_out = result.metadata.thumb_urls
        trailer_out = result.metadata.trailer_urls
        images_materialized = False
        image_step_failed = False  # (fork) 图片步整个出错
        local_failures: list[str] = track_local_failures()  # (fork) 单张写盘 / 写库没写成的
        cover_missing = False  # (fork) 写库后据此记「封面没下到」
        covers_checked: str | None = None  # (fork) 这次比对过的 DUGA 封面
        hd_checked_input: str | None = None  # (fork) 这次做过取舍的高清大图
        image_inputs: str | None = None  # (fork) 这次物化的输入 (聚合给的候选), 物化成功写库后记进第二层
        # (Q235) 用缓存重刮 (use_cache 含 metadata, 含按部分重刮) 时, 本地已有同网址的完好图片直接复用, 不再对每张图发 HEAD 核对远端;
        # 只有网址变了 / 文件缺失 / 损坏 / 用户要求强制刷新 (use_cache 不含 metadata) 才请求.
        revalidate_images = not use_metadata_cache
        # 图片步开始前重取设置与网络栈; 来历记这一步实际用的那份.
        images_hot = self._hot()
        web_client = self._current_web_client()
        log_hot_change("images", start_hot, images_hot, IMAGES_SCOPES, number=payload.number)
        if web_client is not None and scope.images and not payload.offline:  # (fork) 离线采用不联网: 图片保持库里现值
            covers_input = covers_digest(result.metadata)  # (fork)
            image_inputs = inputs_digest(result.metadata)  # (fork) 探测封面、兜底回合加进来的不算输入: 离线算不出它们
            hd_input = hd_digest(result.metadata)  # (fork)
            await self._add_dvd_cover(result, payload.number, web_client, locked_now)
            try:
                # 封面字段锁着 (用户选定过) 时库里那张才是封面: 用它来裁海报、核对, 不用这次刮到的主图 (可能就是被换掉的错图).
                materialize_thumbs = (
                    list(prior.thumb_urls)
                    if prior is not None and prior.thumb_urls and str(MetadataField.THUMB_URLS) in locked_now
                    else result.metadata.thumb_urls
                )
                # (fork) 海报锁着时同理: 库里那张就是海报, 不裁不换
                pin_thumb = bool(prior is not None and prior.thumb_urls and str(MetadataField.THUMB_URLS) in locked_now)
                pin_poster = bool(
                    prior is not None and prior.poster_urls and str(MetadataField.POSTER_URLS) in locked_now
                )

                image_client = web_client  # 闭包里不保留上面 ``is not None`` 的收窄

                async def materialize(
                    thumbs: list[str], thumb_sources: Mapping[str, str] | None = None
                ) -> MaterializedImages:
                    # 第一层: 下载记录要带上这部片与各网址出自的站 (``item_sources``), 由 ResourceStore 在下载处写 ``resource_fetches``.
                    # (fork) 封面兜底回合再物化时 ``thumb_sources`` 是新封面候选出自的站
                    item_sources = with_thumb_sources(result.metadata.item_sources, thumb_sources)
                    with (
                        resource_context(
                            subject_kind="movie",
                            subject_key=payload.number,
                            metadata_id=prior.id if prior is not None else None,
                            task_id=get_task_id(),
                            sites=ResourceSites.build(
                                item_sources,
                                result.metadata.item_origins,
                                result.metadata.extrafanart_urls,
                                extra=result.metadata.poster_fallback,
                            ),
                        ),
                        release_scope(result.metadata.release),
                    ):  # (fork) 占位图重试间隔看发行日
                        return await materialize_images(
                            list(prior.poster_urls)
                            if pin_poster and prior is not None
                            else result.metadata.poster_urls,
                            thumbs,
                            result.metadata.trailer_urls,
                            self._resource_store,
                            image_client,
                            images_hot,
                            self._resource_store.data_dir,
                            content_type=content_type,
                            extrafanart_urls=result.metadata.extrafanart_urls,
                            fallback_poster_urls=list(result.metadata.poster_fallback),
                            revalidate_remote=revalidate_images,
                            pin_thumb=pin_thumb,
                            pin_poster=pin_poster,
                            ratio_gate=RatioGate(  # (fork) 来源取舍: 排在 DMM 前面的图宽高比要与 DMM 一致
                                thumb_sources=item_sources.get("thumb_urls", {}),
                                poster_sources=item_sources.get("poster_urls", {}),
                                demoted_sites=frozenset(
                                    str(item.get("site")).split(":", 1)[0] for item in result.demoted_sources
                                ),
                                jacket_tolerance=images_hot.scraping.cover_ratio_tolerance,
                                poster_tolerance=images_hot.scraping.poster_ratio_tolerance,
                            ),
                            duga_covers=result.metadata.duga_covers,  # (fork)
                            edition_covers=result.metadata.edition_covers,
                            edition_posters=result.metadata.edition_posters,
                            javdb_preview=javdb_preview(self._factory, result),  # (fork)
                            stills_other_edition=result.metadata.stills_other_edition,  # (fork) 与 inputs_digest 同一份
                            stills_redrawn=result.metadata.stills_redrawn,  # (fork)
                            # (fork) 现用封面: 新挑的是同一画面、又不明显更大就不换
                            current_cover=_current_cover(prior),
                            current_stills=_current_stills(prior),  # (fork)
                            current_poster=_current_poster(prior),  # (fork) 不用更小的同一画面换掉它
                        )

                materialized = await materialize(materialize_thumbs)
                # 锁定的字段值不换 (库里原值保留), 取舍留痕就不并入: 它描述的不是库里的值.
                kept_locked = locked_now | {str(f) for f in (*held_by_lock, *preserved_by_scope)}
                if materialized.extrafanart_urls is not None:  # (fork) 剧照取实际下到图的那一组 (显示与 NFO 取首组)
                    result.metadata.extrafanart_urls = materialized.extrafanart_urls
                # (fork) 带 parts / only_sites 时兜底回合在只读快照的范围外: 没点名的兜底站不请求,
                # 只重做图片时库里没有快照的站例外 (``scrape_parts.stills_round_sites``)
                round_sites = (
                    stills_round_sites(
                        rescue_sites,
                        only,
                        stored.raw if stored is not None else None,
                        images_part=scope.active and scope.images and sb is None and not payload.offline,
                    )
                    if limited
                    else rescue_sites
                )
                # (fork) 其余兜底站这次不请求, 但库里的快照照常读 (不论这次用不用缓存, 同 ``cache_only_sites``):
                # 以前从它们补到的封面 / 剧照不能因为这次没点名就丢掉
                stored_only = [site for site in rescue_sites if site not in round_sites]
                round_snapshots = (
                    {
                        **{
                            key: snap
                            for key, snap in (stored.raw if stored is not None else {}).items()
                            if key.split(":", 1)[0] in stored_only
                        },
                        **(cache_raw or {}),
                    }
                    if stored_only
                    else cache_raw
                )
                # (fork) 兜底回合也沿用「没有」: 记忆里的, 加上这次刮削刚答过的
                missing = set(remembered) | misses_in(collector.attempts)
                source_hashes = {  # (fork) 下架片剧照兜底: 剧照全部失效时再请求只补剧照的兜底来源并重下
                    **source_hashes,
                    **await run_stills_round(
                        report=materialized.extrafanart_report,
                        locked=kept_locked,
                        query=q,
                        crawlers={**crawlers, **rescue_crawlers},
                        result=result,
                        rescue_sites=rescue_sites,
                        stored_only=stored_only,
                        rescue_fields=rescue_fields,
                        rescue_ids=self._rescue_sources,
                        on_demand=on_demand,
                        start_hot=start_hot,
                        images_hot=images_hot,
                        # 有意用 cache_raw (点名重刷的站已排除): 剧照兜底只读这次当缓存复用的快照 (外加不许请求的站在库里的快照)
                        snapshots=round_snapshots,
                        store=self._resource_store,
                        client=web_client,
                        metadata_id=prior.id if prior is not None else None,
                        task_id=get_task_id(),
                        record_sources=lambda c: self._record_sources(c, payload, variant, first_rows),
                        revalidate_remote=revalidate_images,
                        known_missing=missing,  # (fork)
                    ),
                }
                cover_round = (
                    await run_cover_round(  # (fork) 封面兜底: 封面一张也没下到时请求只补封面的兜底来源并重新物化
                        missing=materialized.cover_missing,
                        locked=kept_locked,
                        query=q,
                        crawlers={**crawlers, **rescue_crawlers},
                        result=result,
                        rescue_sites=rescue_sites,
                        stored_only=stored_only,
                        rescue_fields=rescue_fields,
                        rescue_ids=self._rescue_sources,
                        on_demand=on_demand,
                        snapshots=round_snapshots,
                        rematerialize=materialize,
                        record_sources=lambda c: self._record_sources(c, payload, variant, first_rows),
                        known_missing=missing,  # (fork)
                        has_poster=await has_real_poster(self._resource_store, materialized.poster_urls),  # (fork)
                    )
                )
                source_hashes = {**source_hashes, **cover_round.hashes}
                had_archive_gap = (
                    prior is not None
                    and prior.id is not None
                    and bool(await self._repo.unresolved_rescue_failures(ARCHIVE_SITE, metadata_ids=[prior.id]))
                )  # (fork)
                if (
                    gap := archive_gap_entry(materialized.extrafanart_report, had_gap=had_archive_gap)
                ) is not None:  # (fork) 存档剧照没做完 = 可补抓; 旧缺口这次已由站点补齐 = 解决
                    result.rescue_report.append(gap)
                    rescue_fields = {**rescue_fields, ARCHIVE_SITE: (INCOMPLETE,)}
                if cover_round.images is not None:
                    materialized = cover_round.images
                    if materialized.extrafanart_urls is not None:
                        result.metadata.extrafanart_urls = materialized.extrafanart_urls
                for note_field, notes in materialized.ratio_notes.items():
                    if note_field not in kept_locked:
                        result.field_notes.setdefault(note_field, []).extend(notes)
                poster_out = materialized.poster_urls
                thumb_out = materialized.thumb_urls
                trailer_out = materialized.trailer_urls
                compared = [n for n in materialized.ratio_notes.get("thumb_urls", ()) if n.startswith(COMPARE_NOTES)]
                if compared and not any(note.startswith(RETRY_NOTES) for note in compared):
                    covers_checked = covers_input  # (fork) 原封面或候选大图一时没下到的不算比过, 之后再试
                elif (
                    not compared
                    and thumb_out[:1] == result.metadata.thumb_urls[:1]
                    and any(map(is_duga, thumb_out[:1]))
                ):
                    covers_checked = covers_input  # (fork) 首选候选本来就是 DUGA 图, 无从比: 记下, 免得一直算没比过
                if materialized.hd_compared:
                    hd_checked_input = hd_input  # (fork)
                if materialized.borrowed_thumbs:  # (fork, Q625)
                    result.metadata.item_sources.setdefault("thumb_urls", {}).update(materialized.borrowed_thumbs)
                self._note_materialized_origins(result.metadata, materialized.origins)
                images_materialized = True
                cover_missing = materialized.cover_missing
            except Exception as exc:
                image_step_failed = True  # (fork)
                task_issues.warn("图片没处理成", payload.number, exc)  # (fork)
                current().warning(
                    "image materialization failed, keeping raw urls", number=payload.number, exc_info=True
                )

        if not payload.offline:  # 离线采用: 图片字段整个保持库里现值, 降级站海报的留痕也不记
            if not images_materialized and not poster_out:
                poster_out = list(result.metadata.poster_fallback)  # 没物化成: 海报留空的话, 降级站的海报是最后的候选
            self._note_fallback_posters(result.metadata, poster_out)

        await self.report_progress(len(SCALAR_FIELDS) + 1, progress_total, "materialize")

        # 写库前重读库里这部片: 开头读的 prior 到现在可能过了很久 (翻译、下载图片), 其间用户点了「是网上那部」放行站点会改 raw 里的放行标记;
        # 拿开头的旧值带标记会把这次点击冲掉. 放行标记以写库前这一刻的为准.
        latest = await self._repo.get_metadata_by_number(payload.number, variant)
        prior = latest if latest is not None else prior
        # (fork) 离线采用不动图片: 现值已不在按当前规则算出的候选里的, 写库后排一次「只重做图片」(先用缓存, 联网只为下载图片)
        image_drifted = (
            image_drift(
                prior,
                result.metadata,
                set(prior.locked_fields or []),
                materialized=await self._last_materialized(prior),
                settled_hd=await self.settled_covers(prior, result.metadata),
            )
            if payload.offline and scope.images and prior is not None
            else {}
        )
        if payload.offline and scope.images and prior is not None:  # (fork, Q573)
            found = await self.restorable_images(prior, {**(prior.raw or {}), **result.raw}, result.metadata)
            image_drifted = {**image_drifted, **{name: {} for name in found}}

        # (fork) 图片步没做完: 会被改掉的库里图片字段保持原值 (免得本地裁好的海报被外站小图地址盖掉), 过一会只重做图片
        image_incomplete = image_step_failed or bool(local_failures)
        if local_failures:
            task_issues.warn("图片没写成", payload.number, f"{len(local_failures)} 张写盘或写库出错")
        image_kept: set[MetadataField] = set()
        if image_incomplete and prior is not None:
            written = {
                MetadataField.POSTER_URLS: (prior.poster_urls, poster_out),
                MetadataField.THUMB_URLS: (prior.thumb_urls, thumb_out),
                MetadataField.TRAILER_URLS: (prior.trailer_urls, trailer_out),
            }
            failed = (
                set(written)
                if image_step_failed
                else _image_fields_failed(result.metadata, local_failures)  # 按字段: 一张剧照写不成不挡海报
            )
            image_kept = {
                name for name, (old, new) in written.items() if name in failed and old and list(old) != list(new)
            }
            if image_step_failed and prior.extrafanart_urls:
                image_kept.add(MetadataField.EXTRAFANART)

        # 「重新开始」重提的刮削: 旧 NFO 导入成功后才清上一轮的字段审核 (没导入成功什么也不动); 导入留下的锁已在上面规划好, 随 upsert 解开.
        cleared_reviews = 0
        if payload.reimport_reset and legacy is not None:
            existing = await self._repo.get_metadata_by_number(payload.number, variant)
            if existing is not None and existing.id is not None:
                cleared_reviews = await self._repo.clear_stale_field_reviews(
                    [existing.id],
                    fields=payload.reimport_fields or None,
                    skip_fields=held_by_lock | preserved_by_scope,
                )
                current().info("stale field reviews cleared", metadata_id=existing.id, cleared=cleared_reviews)

        # 写库并关联 MediaFile. Metadata.actors 仍是展示名; 性别写入 Actor 空位.
        cast = result.metadata.actors
        stale_plan = self._stale_plan(
            result,
            route,
            rescue,
            ambiguous,
            failure_stamp,
            nfo_attempted=nfo_attempted,
            nfo_from_snapshot=snapshot_import is not None,
            cache_only=unasked_sites,
        )
        # 快照来自库里: 不再原样写回 (保持它的内部标记; 读文件失败时照常标「没找到」), 只在这次的聚合里用过.
        written_raw = {
            key: snap for key, snap in result.raw.items() if not (snapshot_import is not None and key == NFO_SOURCE)
        }
        incoming_raw = {
            **self._carry_released({**written_raw, **result.identity_raw}, prior),
            # (fork) 离线采用: 沿用的旧标记里去掉旧 NFO 这个依据
            **(
                self._witness_free_marks((prior.raw if prior is not None else None) or {}, result) if rejudge_on else {}
            ),
        }
        # (fork) 这次一张图都没取到的字段 (多是兜底回合失败或没跑): 现用的图还站得住就保持, 不清掉
        if images_materialized and not image_incomplete and prior is not None:
            image_kept |= await fields_left_without_images(
                self._resource_store,
                prior,
                {**(prior.raw or {}), **incoming_raw},
                {
                    MetadataField.POSTER_URLS: poster_out,
                    MetadataField.THUMB_URLS: thumb_out,
                    MetadataField.TRAILER_URLS: trailer_out,
                    MetadataField.EXTRAFANART: result.metadata.extrafanart_urls,
                },
                images_hot.scraping.download_resources,
            )
            # (fork, Q573) 现用网址已经是占位图、这次也只给占位图: 换回记过的那张
            restored = await restored_images(
                self._resource_store,
                lineage_runtime.get_store(),
                prior,
                {**(prior.raw or {}), **incoming_raw},
                {MetadataField.THUMB_URLS: thumb_out, MetadataField.POSTER_URLS: poster_out},
                images_hot.scraping.download_resources,
            )
            thumb_out = restored.get(MetadataField.THUMB_URLS, thumb_out)
            poster_out = restored.get(MetadataField.POSTER_URLS, poster_out)
        # (fork) 保持库里现值的字段里出自「另一部片」的部分撤下, 那些字段改为照写
        keep_back = _Withdrawal.of(
            result,
            prior,
            incoming_raw,
            images_kept=adopt_kept | set(scope.keep_fields) | image_kept,
            values_kept=model_kept,
            links_kept=model_kept_links,
            locked=locked_now | {str(f) for f in (*held_by_lock, *preserved_by_scope)},
        )
        if keep_back.images:
            poster_out, thumb_out, trailer_out = (
                result.metadata.poster_urls if MetadataField.POSTER_URLS in keep_back.images else poster_out,
                result.metadata.thumb_urls if MetadataField.THUMB_URLS in keep_back.images else thumb_out,
                result.metadata.trailer_urls if MetadataField.TRAILER_URLS in keep_back.images else trailer_out,
            )
            if payload.offline and scope.images:  # 撤下后按候选重挑并下载
                image_drifted = {  # 剧照在明细里叫 ``extrafanart_urls``
                    **image_drifted,
                    **{"extrafanart_urls" if f is MetadataField.EXTRAFANART else str(f): {} for f in keep_back.images},
                }
        adopt_kept -= keep_back.fields
        image_kept -= keep_back.fields
        model_kept_links = model_kept_links and not keep_back.links
        await self._keep_unread_links(result, prior, incoming_raw, payload.number)  # (fork)
        cast_before = await self._cast_before(payload.number, variant)  # (fork, Q336)
        async with lineage_write("scrape", manual_record=True):
            meta = await self._repo.upsert_metadata(
                number=payload.number,
                variant=variant,
                content_type=payload.content_type,
                actor_genders={item.name: item.gender for item in cast if item.gender != ActorGender.UNKNOWN},
                title=result.metadata.title,
                actors=[item.name for item in cast],
                studio=result.metadata.studio,
                publisher=result.metadata.publisher,
                release=result.metadata.release,
                release_physical=result.metadata.release_physical,
                release_digital=result.metadata.release_digital,
                runtime=result.metadata.runtime,
                tags=result.metadata.tags,
                series=result.metadata.series,
                plot=result.metadata.plot,
                directors=result.metadata.directors,
                poster_urls=poster_out,
                thumb_urls=thumb_out,
                trailer_urls=trailer_out,
                extrafanart_urls=result.metadata.extrafanart_urls,
                scores={s.site: s.score for s in result.metadata.scores},
                external_ids=result.metadata.external_ids,
                source_urls=result.metadata.source_urls,
                field_sources=result.field_sources,
                # 被身份核对排除的站不再删快照: 带 ``_identity`` 标记随 raw 一起保留 (``current_sources`` 跳过它, 缓存模式重新请求).
                raw=incoming_raw,
                # raw 一律按站点合并: 本次取得的站整份替换, 没取得的 (失败、查无此片、没查) 保留旧快照;
                # 失败的站在旧快照里记「最近失败」. 不删任何快照.
                merge_raw=True,
                stale=stale_plan,
                tag_glyph_target=translate_hot.tag_glyph_target() if translator is not None else None,
                release_locks=released_locks,
                keep_fields=[
                    *(f for f in scope.keep_fields if f not in keep_back.fields),
                    *adopt_kept,
                    *(
                        f
                        for f in _legacy_nfo_fields(result.field_sources)
                        if not (plot_cleaned and f is MetadataField.PLOT)
                    ),
                    *unsupplied_kept,
                    *image_kept,
                ],  # (fork) 按部分重刮: 范围外的字段保持库里现值; 离线采用: 需要模型的字段与图片字段也保持; 取自旧 NFO 的字段、网上没给值的字段保持现值
                keep_links=scope.keep_links or model_kept_links,
            )

        assert meta.id is not None
        await attach_scope_metadata(meta.id)
        if (sources := sources_runtime.get_store()) is not None:  # (fork, Q411) 要在读第一层之前
            await sources.claim_movie_snapshots(meta.id, first_rows)
        first_layer = await self._first_layer(meta)  # (fork) 复用的快照沿用第一层原来的哈希
        cast_record = await self._cast_record(  # (fork, Q336)
            meta, result, payload, cast_before, approved=approved_costars, revoked=suppressed_costars
        )
        await self._record_lineage(
            meta,
            result,
            bound,
            payload,
            translation_events,
            first_layer=first_layer,
            kept=adopt_kept | set(unsupplied_kept) | image_kept,
            kept_links=model_kept_links,
            no_translator=translator is None,
            untranslated=unwritten,
            cast=cast_record.write if cast_record is not None else None,  # (fork, Q336)
        )
        if images_materialized and not image_incomplete and image_inputs is not None:  # (fork)
            await self._record_materialized(meta, image_inputs, covers_checked, hd_checked_input)
        if image_inputs is not None and result.metadata.duga_covers and covers_checked is None:  # (fork)
            await defer_offer(self._resource_store.data_dir, meta.id)
        self._check_layer_hashes(source_hashes, meta, payload.number, first_layer)
        await self._record_actor_site_ids(written_raw, meta.id)
        # 第二层: 名单之外的共演的补入 / 待审记录 (各来源的原始名单仍在 raw). 演员字段保持库里现值时 (离线采用需要模型, 或只重取图片 /
        # 只重译) 不动.
        if MetadataField.ACTORS not in adopt_kept and (
            MetadataField.ACTORS not in scope.keep_fields or MetadataField.ACTORS in keep_back.fields  # (fork)
        ):
            held_names = [r.name for r in await self._repo.list_costar_records(meta.id)]
            entity_ids = await self._repo.actor_ids_by_name([*held_names, *(str(e["name"]) for e in result.costars)])
            await self._repo.replace_costar_records(
                meta.id,
                result.costars,
                entity_ids,
                summaries=cast_record.summaries if cast_record is not None else None,  # (fork, Q336)
                trigger=cast_record.write.trigger if cast_record is not None else None,  # (fork, Q336)
            )
        # 封面核对 (落盘前确认): 各站封面差别太大 / 只有低清图 / 与已有本地图片不同, 记成封面待审. 封面字段锁着 (含用户选定过) 不核对.
        if (
            web_client is not None
            and scope.images
            and not payload.offline  # 离线采用不联网, 不核对封面
            and str(MetadataField.THUMB_URLS)
            not in (set(meta.locked_fields) | {str(f) for f in (*held_by_lock, *preserved_by_scope)})
        ):
            await self._review_covers(
                meta,
                meta.thumb_urls,
                result.metadata,
                bound,
                images_hot,
                web_client,
                unverified_cids(result.field_notes.get(str(MetadataField.THUMB_URLS), ())),
                swapped=any(n.startswith(USED_NOTE) for n in result.field_notes.get("thumb_urls", ()))  # (fork)
                or bool(
                    meta.thumb_urls
                    and is_duga(meta.thumb_urls[0])
                    and await duga_was_compared(lineage_runtime.get_store(), meta.id, meta.thumb_urls[0])
                ),
            )
        # 锁定的字段库里仍是旧值, 它的还原记录不留.
        locked = set(meta.locked_fields)
        if scope.reads_text:  # (fork) 只重做图片时不动还原记录
            await self._repo.record_unmask(
                meta.id,
                [item for item in unmasked if item.field not in locked],
                tags=None if str(MetadataField.TAGS) in locked else restored_tags,
                # (fork) 要调模型而保持现值的字段: 值没动, 它的还原记录与待审原样留着. 从被排除站撤下来的 (不在 ``adopt_kept`` 里) 不算.
                untouched={f for f in model_kept & adopt_kept if str(f) not in locked},
            )
        # 身份待审: 只看站级身份核对「存疑」的结论 (旧 NFO 不参与), 有就搁置, 没有就清掉 (见 ``update_identity``).
        site_finding = source_identity_finding(
            [*result.identity_disputes, *current_undecided()],
            bound.duration if bound else None,
        )
        unverified_sites = _unverified_sites(
            result.sites_queried,
            result.failed_sites,
            current().site_outcomes(),
            {*result.frozen_sites, *result.skip_reasons},
        )
        if payload.offline and prior is not None:  # (fork) 原来不供值的 held 这次按快照定了排除: 算核对过, 旧待审能结案
            held_before = {
                key.split(":", 1)[0]
                for key, snap in (prior.raw or {}).items()
                if isinstance(mark := (snap or {}).get(IDENTITY_MARK), Mapping) and mark.get("state") == "held"
            }
            unverified_sites -= held_before & {str(item["site"]) for item in result.excluded_sources}
        # (fork) 按部分重刮: 范围外字段的值没动, 它们的旧判定行也原样留着 (只重译时不改别的字段的旧 NFO 判定).
        out_of_scope_reviews: set[MetadataField] = (
            set(scope.keep_fields) & set(RECONCILE_FIELDS) if scope.active else set()
        )
        # 离线采用时要模型的 / 离线不联网的字段值保持库里现值, 但旧 NFO 判定行的结案与字段值无关 (旧 NFO 不再参与判断), 照样结案 (否则离线重算
        # 反复数到它们、采用也不收敛); 只有聚合规则转人工的行 (``规则:`` 开头, 值没重算时它的依据也没重算) 随字段保留.
        if adopt_kept:
            kept_here = set(adopt_kept) & set(RECONCILE_FIELDS)
            rows_here = [r.review for r in (await self._repo.list_nfo_reviews(metadata_id=meta.id, limit=1000))[0]]
            out_of_scope_reviews |= {
                r.field for r in rows_here if r.field in kept_here and r.reason.startswith(RULE_REASON_PREFIX)
            }
        if legacy is not None:
            # (fork, 2026-12-19) 旧 NFO 不再产生字段判定行: 以前留下的旧行 (冲突待审 / 大模型 / 规则定值) 在这里按新规则结案 (清掉, 取值已按网上重算);
            # 用户亲手定过的 (MANUAL) 与用户锁着的字段、范围外的字段原样保留. 聚合规则转人工的行 (发售日单一来源等) 由下面重新同步.
            # 写库事务里核对后仍锁着的 (规划之后被改过) 与规划时就保持的字段一样, 保留原判定行.
            still_locked = {name for name in released_locks if str(name) in meta.locked_fields}
            await self._repo.replace_nfo_reviews(
                meta.id,
                [],
                keep={*held_by_lock, *still_locked},
                preserve=preserved_by_scope | out_of_scope_reviews,
            )
        elif not ambiguous:
            # 没读旧 NFO 文件 (用库里的快照兜底、兜底出错退回普通刮削、或库里根本没有快照): 同样把旧判定行按新规则结案 (旧 NFO 不参与判断, 这些行
            # 不会再有人处理); 用户锁着的字段 (有用户证据) 保留原行, 旧版本留下的锁 (没有用户证据) 只保留原行、不改 (判定行与锁是两回事, 没有「字段被手改」).
            # 兜底出错 (``outcome`` 为空) 时只是没补上旧 NFO 才有的值, 结案照做并记一条日志说明原因.
            if snapshot_import is not None and snapshot_import.outcome is None:
                current().info("legacy nfo snapshot fallback unavailable, closing old field reviews anyway")
            locked_here = {field for field in map(_lock_field, meta.locked_fields) if field is not None}
            old_rows = [row.review for row in (await self._repo.list_nfo_reviews(metadata_id=meta.id, limit=1000))[0]]
            mine = {field for field in map(_lock_field, user_locked(meta, old_rows)) if field is not None}
            await self._repo.replace_nfo_reviews(
                meta.id,
                [],
                keep=locked_here & mine,
                preserve=(locked_here - mine) | out_of_scope_reviews,
            )
        unreviewable = {MetadataField.SERIES} if census.unavailable else set()  # (fork) 核对不了时原有的系列待审不动
        await self._sync_rule_reviews(
            meta, result, held_by_lock, {*preserved_by_scope, *adopt_kept, *unreviewable}, scope
        )
        if payload.offline and payload.no_organize and sb is None and meta.id is not None:  # (fork) 采用重算结果
            # 图片没重新核对过的 (范围不含图片) 传 None: 说不清要不要重做, 照旧记着
            await self._settle_recompute(meta.id, images_queued=set(image_drifted) if scope.images else None)
        # 绑定前这个文件挂的影片: 改番号重刮后文件换了影片, 旧影片那边少了一段, 也要重判 (撤掉或改判旧副本的审核).
        before = await self._repo.get_media_file(payload.media_file_id) if payload.media_file_id is not None else None
        previous_metadata_id = before.metadata_id if before is not None else None
        # (fork) 刮削进行中文件名换了番号 (监控改了行上的番号): 不记身份待审、不把行挂回这次按旧番号刮到的影片, 也不按它整理.
        renumbered = file is not None and before is not None and before.number != file.number
        if bound is not None and bound.id is not None and not ambiguous and not renumbered:
            # 区分不了是哪部片时没有核对任何站点: 不碰这个文件已有的身份待审 (否则站级存疑会被当作「没被查询」清掉).
            # 按条目重刮时记在条目已绑定的文件上 (``bound``).
            await update_identity(
                self._repo,
                bound.id,
                meta.id,
                site_finding=site_finding,
                unverified_sites=unverified_sites,
            )
            if result.released_invalid:
                # 用户放行过的站后来换成了另一部片 (比对维度冲突): 放行失效, 「是网上那部」的选择不再成立, 转回待确认.
                await self._reopen_invalid_release(bound.id, result.released_invalid)

        if renumbered:
            current().warning(
                "file renumbered during scrape, not linked",
                media_file_id=payload.media_file_id,
                metadata_id=meta.id,
                number=before.number if before is not None else None,
            )
        else:
            await finalize_media_file(self._repo, payload.media_file_id, meta.id)
        duration_checked = True
        try:
            # 标称片长可能刚变: 按库里已存的文件时长核对一次 (只读库, 不碰磁盘). 刮到的这个文件的整理由下面的后继负责.
            await check_durations(
                self._repo,
                self._hot().video_info,
                list(dict.fromkeys(i for i in (meta.id, previous_metadata_id) if i is not None)),
                exclude_organize=[payload.media_file_id] if payload.media_file_id is not None else (),
                organize=not payload.no_organize,
            )
        except Exception:
            # 不 fail-open: 没核对成就不排自动整理 (否则片长不符的文件可能在审核记录建出来之前被整理走), 留待下次刮削或核对.
            duration_checked = False
            current().error("duration check failed; auto organize skipped", metadata_id=meta.id, exc_info=True)
        if self._hot().nfo.duplicate_check:
            try:
                # (fork) 同番号同版本的库内重复在这里就登记进重复审核 (之前要等到整理时才发现, STSK-031 一部片在单集库与系列库各有一份)
                held = await _register_library_duplicates(self._repo, meta)
                if held:
                    current().info("duplicate copies registered for review", number=meta.number, media_file_ids=held)
            except Exception:
                current().error("duplicate registration failed", metadata_id=meta.id, exc_info=True)
        if duration_checked and not renumbered and payload.media_file_id is not None and not payload.no_organize:
            try:
                # 多段副本的最后一段刮完、核对通过: 先刮完、被自动整理暂缓的其余分段补排整理.
                await release_completed_copy(self._repo, payload.media_file_id)
            except Exception:
                # 只影响其余分段 (停在原处, 手动整理或重刮可放行), 不连累本文件的整理后继.
                current().error(
                    "organize for completed copy failed", media_file_id=payload.media_file_id, exc_info=True
                )

        # 来历: 记下本次实际执行的步骤, 每步各记它实际用的那份设置 (聚合与旧 NFO 为构造时那一代, 翻译 / 图片为各自开始时的).
        step_runs = (
            (translator is not None and scope.translates, ProvenanceStage.TRANSLATE, translate_hot),
            (images_materialized, ProvenanceStage.IMAGES, images_hot),
            (legacy is not None, ProvenanceStage.LEGACY_NFO, start_hot),
        )
        # (fork) 按部分重刮只记范围内的步骤: 范围外的步骤这次没动, 它们的来历记录原样留着.
        in_scope = {
            ProvenanceStage.AGGREGATE: not scope.active or ScrapePart.metadata in scope.parts,
            ProvenanceStage.TRANSLATE: scope.translates,
            ProvenanceStage.IMAGES: scope.images,
            ProvenanceStage.LEGACY_NFO: scope.reconciles_nfo,
        }
        used: dict[ProvenanceStage, HotSettings] = {
            **({ProvenanceStage.AGGREGATE: start_hot} if in_scope[ProvenanceStage.AGGREGATE] else {}),
            **{stage: step_hot for ran, stage, step_hot in step_runs if ran},
        }
        # 本次没跑的可选步骤: 旧记录对应的结果已不在库里 (图片物化失败时库里已换回原始地址), 删掉, 否则一直算作受影响
        # 且重做也消不掉. aggregate 每次都记; nfo_write 归整理, 不动.
        skipped = [
            stage
            for ran, stage, _ in step_runs
            if not ran and in_scope[stage] and not (stage is ProvenanceStage.IMAGES and image_kept)  # (fork) 保持原值的
        ]
        await record_provenance_by_stage(self._repo, meta.id, used, drop=skipped)

        # 为尚未刮削的演员扇出 ACTOR_SCRAPE.
        actor_followups = (
            await self._actor_scrape_followups(
                meta.actors, no_organize=payload.no_organize or payload.offline
            )  # (fork)
            if scope.actor_followups
            else []
        )
        if scope.actor_followups:  # (fork)
            actor_followups += await self._film_page_followups(result.costars, None if payload.offline else meta.number)
        cast_followups = await self._unasked_cast_followups(payload, variant, meta, partial=scope.active)  # (fork)
        image_followups = _image_redo_followups(payload, variant, meta.id, sorted(image_drifted))  # (fork)
        retry_translation = retry_followups(  # (fork)
            plot_result,
            metadata_id=meta.id,
            number=payload.number,
            content_type=payload.content_type,
            variant=variant,
            media_file_id=payload.media_file_id,
            retried=payload.translation_retry,
        )
        # 库开启自动整理时为本次刮削的文件扇出 ORGANIZE.
        organize_followups = (
            await self._auto_organize_followups(payload, file) if duration_checked and not renumbered else []
        )

        await self.report_progress(progress_total, progress_total, "done")

        current().info(
            "scrape completed",
            metadata_id=meta.id,
            sites_used=len(set(result.field_sources.values())),
            fields_resolved=len(result.field_sources),
            failed_sites=result.failed_sites,
            skipped_by_prefix=result.skipped_by_prefix,
            fallback_sites=result.fallback_sites,
            fallback_hits=result.fallback_hits,
            rescue_sources=result.rescue_sources,
            rescue_accepted=result.rescue_accepted,
            excluded_sources=[item["site"] for item in result.excluded_sources],
            disputed_sources=[item["site"] for item in result.identity_disputes],
            held_sources=[item["site"] for item in result.held_sources],
            witness=result.witness["decision"] if result.witness is not None else None,
            actor_followups=len(actor_followups),
            organize_followups=len(organize_followups),
        )
        if result.failed_sites or translation_failures:  # (fork, Q492) 部分失败的任务至少有一条 WARNING
            current().warning(
                "scrape completed with failures",
                number=payload.number,
                sites=failed_site_reasons(result.failed_sites, current().site_outcomes()),
                translation=[f"{item.field}: {item.kind}" for item in translation_failures],
            )

        await queue_performer_flag_recompute(self._repo, self._hot(), metadata_id=meta.id)  # (fork)
        await record_rescue_report(  # (fork) 兜底站失败记录与恢复后自动补抓 (Q214)
            self._repo,
            self._hot(),
            meta,
            get_task_id(),
            # (fork) 只读快照的兜底站 (按部分重刮 / 点名补抓里没点名的) 没有答复过, 不算站点的答复: 免得清零连续失败数、误判「恢复」
            [
                *(r for r in result.rescue_report if _scope_answered(r["site"], result.frozen_sites, payload)),
                *named_site_answers(payload.only_sites, current().site_outcomes(), result.rescue_report),
            ],
            rescue_fields,
            named=payload.only_sites if payload.ask_named else (),  # (fork)
        )
        if not payload.offline:  # (fork) 缺必需项的片: 记下哪些站答复过
            await note_online_scrape(
                self._repo,
                self._hot(),
                meta,
                payload,
                outcomes=current().site_outcomes(),
                report=result.rescue_report,
                skip_reasons=result.skip_reasons,
            )
        if sb is None:  # (fork) 「暂时找不到」只重判这一部
            await note_source_gaps(self._repo, self._hot(), meta)
        found = site_failures.classify(  # (fork) 系列页没取到的站同样算进单站重试
            [*current().site_outcomes(), *site_failures.page_failures(series_page_failed)], skip=result.rescue_sources
        )
        missing = (  # (fork) 图片来源给了地址、最终没下到: 记问题, 网络类的过一会只重做图片
            await image_missing.find_missing(
                self._resource_store,
                kinds=images_hot.scraping.download_resources,
                cover_missing=cover_missing,
                thumbs=meta.thumb_urls,
                posters=meta.poster_urls,
                stills=meta.extrafanart_urls or {},
                sources=result.metadata.item_sources,
                locked=set(meta.locked_fields),
            )
            if images_materialized
            else []
        )
        image_missing.report_missing(payload.number, missing)
        if (  # (fork) 「只重做图片」做成了: 采用时记着「等重做图片」的重算结果结清; 图片步没做完的保持原样
            payload.parts == {ScrapePart.images}
            and not payload.offline
            and payload.no_organize
            and sb is None
            and meta.id is not None
            and images_materialized
            and not image_incomplete
            and not any(m.transient for m in missing)  # 会自动再试的才等; 来源上已经没有的图不再等
        ):
            await self._settle_recompute(meta.id, images_redone=True)
        retry = None
        if sb is None:
            retry = (
                site_failures.scrape_retry(payload, found, partial=True)
                or (image_missing.images_redo(payload, "图片步骤没做完", 1) if image_incomplete else None)
                or image_missing.images_retry(payload, missing)
            )
        return TaskResult(
            success=True,
            retry=retry,
            result=ScrapeResult(
                metadata_id=meta.id,
                field_sources=result.field_sources,
                failed_sites=result.failed_sites,
                stale_sites=stale_sites(meta.raw, failure_stamp.isoformat()),
                stale_fallback_sites=list(result.stale_fallback_sites),
                outcomes=current().site_outcomes(),
                skipped_by_prefix=list(result.skipped_by_prefix),
                fallback_sites=list(result.fallback_sites),
                fallback_hits=list(result.fallback_hits),
                rescue_sources=list(result.rescue_sources),
                rescue_accepted=list(result.rescue_accepted),
                rescue_report=[RescueSiteReport.model_validate(i) for i in result.rescue_report],
                rescue_fields=dict(result.rescue_fields),
                rescue_notes=[RescueNote.model_validate(i) for i in result.rescue_notes],
                costars=[CostarEntry.model_validate(i) for i in result.costars],
                legacy_nfo=legacy[0] if legacy is not None else None,
                pages_missing_sites=collector.pages_missing_sites,
                cleared_field_reviews=cleared_reviews,
                translation_failed=[f for f in translation_failed if f not in kept_for_model],
                kept_for_model=kept_for_model,
                kept_offline=kept_offline,
                # 翻译字段全关 (暂停翻译) 时翻译器还在但什么也没翻: 不算跑过翻译, 不能盖掉此前的翻译失败标记
                translation_ran=translator is not None and bool(translate_hot.llm.translate_fields),
                translation_failures=translation_failures,
                plot_outcome=plot_result,
                warnings=[
                    *result.warnings,
                    *_unmatched_user_warnings(result),  # (fork, Q591)
                    *(cast_record.warnings() if cast_record is not None else []),
                ],
                actor_sources={name: list(keys) for name, keys in result.actor_sources.items()},
                duration_check_failed=not duration_checked,
                excluded_sources=[ExcludedSource.model_validate(item) for item in result.excluded_sources],
                disputed_sources=[ExcludedSource.model_validate(item) for item in result.identity_disputes],
                held_sources=[ExcludedSource.model_validate(item) for item in result.held_sources],
                demoted_sources=[ExcludedSource.model_validate(item) for item in result.demoted_sources],
                duration_relations=dict(result.duration_relations),
                released_invalid={site: list(dims) for site, dims in result.released_invalid.items()},
                witness=WitnessOutcome.model_validate({**result.witness, "filled": result.witness_filled})
                if result.witness is not None
                else None,
                field_disagreements=[FieldDisagreement.model_validate(item) for item in result.field_disagreements],
            ),
            followups=[
                *actor_followups,
                *cast_followups,
                *image_followups,
                *retry_translation,
                *organize_followups,
            ],
        )

    def _swap_masked_sources(
        self,
        result: AggregateResult,
        unmasked: list[FieldUnmask],
        field_priority: Mapping[MetadataField, Sequence[str]],
        field_language: FieldLanguage,
        hot: HotSettings,
        *,
        locked: Collection[str] = (),
        decisions: Decisions | None = None,
    ) -> list[FieldUnmask]:
        """标题或简介的打码还原不了时, 沿该字段的站点链换到第一个干净的来源 (见 ``swap_masked_sources``); 换了的记警告.

        锁定的字段不换 (库值不变). (fork, 2026-12-19) 旧 NFO 不是可信来源: 候选只有网上来源, 不再「改用旧 NFO 的无码值」, 取值来自旧 NFO
        (兜底) 的字段也不再受保护 (网上有干净写法就换); 还原不了就保留打码原文 / 进打码待审.
        """
        if not hot.unmask.enabled:
            return unmasked
        fields = [field for field in SWAP_FIELDS if str(field) not in locked]
        excluded = {item["site"] for item in [*result.excluded_sources, *result.held_sources]}
        candidates = {
            field: [
                field_source_key(site, field, field_language, self._multi_language_sources)
                for site in field_priority[field]
                if site not in excluded
            ]
            for field in fields
        }
        remaining, swaps = swap_masked_sources(
            result.metadata,
            result.raw,
            unmasked,
            candidates,
            lambda field, text: acceptable_text(field, text, field_language, strict=True),
            fields=fields,
            clean_title=lambda title: strip_title_noise(title, hot.scraping.title_noise_patterns) or title,
        )
        for swap in swaps:
            message = (
                f"{swap.field} 的打码还原不了, 由 {swap.original or '原来源'} 改用 {swap.replacement} 的无打码写法"
            )
            result.warnings.append(message)
            current().info(
                "masked field source swapped", field=str(swap.field), **{"from": swap.original, "to": swap.replacement}
            )
        result.field_sources.update(result.metadata.field_sources)
        return remaining

    async def _reopen_invalid_release(self, media_file_id: int, invalid: Mapping[str, list[str]]) -> None:
        review = await self._repo.get_identity_review_by_media(media_file_id)
        if review is None or review.id is None or review.resolution is not IdentityResolution.ONLINE:
            return
        await self._repo.reopen_identity(review.id)
        current().warning("identity release invalidated, review reopened", review_id=review.id, sites=dict(invalid))

    async def _offline_snapshots(self, db_data: Any) -> Any:
        """离线刮削的快照: 来源库当前行 (缺的站退回库里 ``raw``), 同离线重算的沙盒 (``build_sandbox_raw``). 来源库不可用时用库里的 ``raw``."""
        store = sources_runtime.get_store()
        if store is None:
            return db_data
        try:
            rows = await current_snapshots(store, self._repo, db_data.id, db_data.number)
        except Exception:
            current().warning("offline scrape: sources unavailable, using stored raw", exc_info=True)
            return db_data
        return db_data.model_copy(update={"raw": build_sandbox_raw(db_data.raw, rows).raw})

    async def _record_sources(
        self, collector: ObservationCollector, payload: ScrapePayload, variant: str, unowned: list[int]
    ) -> dict[str, str]:
        """第一层: 这次刮削真请求到的站点快照、详情页与失败尝试写进来源库. 写失败只记 error, 不挡刮削.

        演员刮削的接入见 ``handlers/actor_scrape.py::_record_sources`` (subject_kind=actor).
        返回 ``{站键: 快照哈希}`` (写失败 / 没启用时为空), 随后核对第二层看到的是同一份快照 (``_check_layer_hashes``).
        """
        if (
            task_id := get_task_id()
        ) is not None and collector.observations:  # (fork) 内存里也留一份: 磁盘满时来源库可能同样写不进
            _FETCHED.setdefault(task_id, {}).update({o.key: o.payload for o in collector.observations})
        store = sources_runtime.get_store()
        if store is None or not (collector.observations or collector.attempts):
            return {}
        try:
            entries = await self._repo.list_metadata_by_number(payload.number)
            existing = next((m for m in entries if m.variant == variant), None)
            return await store.record_observations(
                siblings=any(m is not existing for m in entries),  # (fork, Q411)
                unowned=unowned,
                subject_kind="movie",
                subject_key=payload.number,
                observations=collector.observations,
                attempts=collector.attempts,
                metadata_id=existing.id if existing is not None else None,
                task_id=get_task_id(),
            )
        except Exception:
            current().error("sources record failed", number=payload.number, exc_info=True)
            return {}

    async def _first_layer(self, meta: Metadata) -> FirstLayer:
        """(fork) 库里 ``raw`` 各站对到来源库的哪一份; 读不了来源库只记 warning (第二层照现算的哈希记)."""
        try:
            by_number = len(await self._repo.list_metadata_by_number(meta.number)) < 2
            return await match_first_layer(
                sources_runtime.get_store(), meta.raw, metadata_id=meta.id, number=meta.number, by_number=by_number
            )
        except Exception:
            current().warning("first layer snapshots unreadable", number=meta.number, exc_info=True)
            return FirstLayer()

    @staticmethod
    def _check_layer_hashes(
        source_hashes: Mapping[str, str], meta: Metadata, number: str, first_layer: FirstLayer | None = None
    ) -> None:
        """第一层的快照哈希必须与第二层记的同一站一致: 这次请求到的站比刚写下的那份 (``source_hashes``), 复用的站要在第一层认得出
        (``first_layer``). 对不上记 warning, 方便追查."""
        found = first_layer or FirstLayer()
        mismatched = {
            site
            for site, sha in source_hashes.items()
            if isinstance(snap := (meta.raw or {}).get(site), Mapping)
            and found.resolved.get(site, payload_sha256(snap)) != sha
        } | {site for site in found.unmatched if site not in source_hashes}
        if mismatched:
            current().warning("sources and lineage snapshot hashes differ", number=number, sites=sorted(mismatched))

    async def _record_lineage(
        self,
        meta: Metadata,
        result: AggregateResult,
        bound: MediaFile | None,
        payload: ScrapePayload,
        translations: Sequence[TranslationEvent] = (),
        *,
        kept: Collection[MetadataField] = (),
        kept_links: bool = False,
        no_translator: bool = False,
        untranslated: Collection[str] = (),
        first_layer: FirstLayer | None = None,
        cast: CastWrite | None = None,
    ) -> None:
        """第二层: 写这次刮削的判定、逐站结论与每个库值的来源. 写失败只记 error, 不挡刮削, 指针不更新 (自检会列出这部片)."""
        store = lineage_runtime.get_store()
        if store is None or meta.id is None:
            return
        try:
            judgment_id = await record_scrape(
                store,
                meta=meta,
                result=result,
                snapshots=meta.raw,
                task_id=get_task_id(),
                media_file_id=payload.media_file_id,
                file_duration=bound.duration if bound else None,
                settings_fingerprint=settings_fingerprint(self._hot().scraping),
                reused_sites={
                    *(o.site for o in current().site_outcomes() if o.outcome is SiteOutcomeKind.CACHE_HIT),
                    *result.stale_fallback_keys,
                    *(key for key in meta.raw if key.split(":", 1)[0] in result.frozen_sites),
                },
                # (fork) 按部分重刮: 范围外字段沿用上一条判定
                # 离线采用保持库里原值的字段 (``kept``) 与按部分重刮范围外的字段一样: 取值沿用上一条判定、来源记库里原值的来源、
                # 译文记录不作废. 没有翻译器 (``no_translator``) 时这次没有译文可记, 现行译文记录也原样保留.
                keep_fields=[str(f) for f in dict.fromkeys([*PartsScope.of(payload).keep_fields, *kept])],
                keep_links=PartsScope.of(payload).keep_links or kept_links,
                translations=translations,
                keep_translations=no_translator,
                keep_translation_fields=untranslated,
                first_layer=first_layer,
                cast=cast,
            )
            await self._repo.set_lineage_judgment(meta.id, judgment_id)
        except Exception:
            current().error("lineage record failed", metadata_id=meta.id, exc_info=True)

    async def _cast_before(self, number: str, variant: str) -> list[CastMember] | None:
        """(fork, Q336) 写库前的演员名单 (连着的演员 id); 读不了返回 ``None`` (第二层改用现行的演员行)."""
        if lineage_runtime.get_store() is None:
            return None
        try:
            prior = await self._repo.get_metadata_by_number(number, variant)
            if prior is None or prior.id is None:
                return []
            return [CastMember(*item) for item in await self._repo.get_movie_cast_members(prior.id)]
        except Exception:
            current().warning("cast before unreadable", number=number, exc_info=True)
            return None

    async def _cast_record(
        self,
        meta: Metadata,
        result: AggregateResult,
        payload: ScrapePayload,
        before: list[CastMember] | None,
        *,
        approved: Sequence[str],
        revoked: Sequence[str],
    ) -> _CastRecord | None:
        """(fork, Q336) 这次写库要交给第二层的演员表上下文与新共演条目的依据摘要. 出错只记, 不挡刮削."""
        store = lineage_runtime.get_store()
        if store is None or meta.id is None:
            return None
        try:
            after = [CastMember(*item) for item in await self._repo.get_movie_cast_members(meta.id)]
            ids_by_name: dict[str, set[int]] = {}
            for change in diff_cast(before or [], after):
                if change.change is ChangeKind.REMOVED and change.actor_id is not None:
                    ids_by_name.setdefault(change.person, set()).add(change.actor_id)
            held = [
                str(e["name"])
                for e in result.costars
                if e.get("status") == str(CostarStatus.PENDING) and e.get("reason") in _PAGE_HELD_REASONS
            ]
            if held:
                for name, actor_id in (await self._repo.actor_ids_by_name(held)).items():
                    ids_by_name.setdefault(name, set()).add(actor_id)
            gaps: dict[str, tuple[CoverageGap, ...]] = {}
            if ids_by_name:
                gaps = await self._repo.costar_coverage_gaps(ids_by_name, meta.number, exclude_metadata_id=meta.id)
            record = _CastRecord(summaries={str(e["name"]): _costar_summary(e, gaps) for e in result.costars})
            record.write = CastWrite(
                after=after,
                before=before,
                annotate=record.recording(
                    _relinks_explained(
                        partial(
                            annotate_from_result,
                            result=result,
                            counter=gaps,
                            adopted=tuple(approved),
                            revoked=tuple(revoked),
                        )
                    )
                ),
                trigger=await self._cast_trigger(store, payload),
                links_known=before is not None,  # 名单没变、只换了连着的演员也记
            )
            return record
        except Exception as exc:
            current().error("cast change context failed", metadata_id=meta.id, exc_info=True)
            failures.lost("cast_changes", "演员表改动记录没写进第二层", exc)
            return None

    async def _cast_trigger(self, store: LineageStore, payload: ScrapePayload) -> CastTrigger:
        """(fork, Q336)"""
        task_id = get_task_id()
        try:
            return await trigger_for_task(self._repo, store, task_id, adopt_run_id=payload.adopt_run_id)
        except Exception:
            current().warning("cast change trigger unavailable", exc_info=True)
            return CastTrigger(
                kind=TriggerKind.ADOPT if payload.offline else TriggerKind.SCRAPE,
                task_id=task_id,
                run_id=payload.adopt_run_id,
                operator=operator_context.or_current("manual"),
            )

    async def _bound_file(self, number: str, variant: str) -> MediaFile | None:
        """条目 (番号 + variant) 已绑定的文件里第一个能读到副本时长的; 没有条目 / 没绑文件 / 都读不到时长取第一个文件.

        按条目重刮 (载荷不带文件) 用它: 文件时长让来源挑对同号异片 (dmm 实体版等), 身份待审也挂在它上面.
        """
        meta = await self._repo.get_metadata_by_number(number, variant)
        if meta is None or meta.id is None:
            return None
        return await pick_bound_file(self._repo, await self._repo.list_media_files(metadata_ids=[meta.id], limit=None))

    async def _identify(self, payload: ScrapePayload, file: MediaFile | None) -> _Identified:
        """同号有多个条目 (兄弟条目) 时定下刮哪一个, 以及要的是哪一部片; 否则 ``(payload.variant, None)``.

        条目的选取: 载荷指明的 variant (已不存在就失败, 不新建), 其次文件已绑定的同号条目, 没有文件时就是主条目,
        其次文件名 / 目录名里的年份与兄弟条目对得上者 (只有一个年份时), 其次主条目; 主条目已不在而同号只剩一个条目时归到它,
        剩多个时无从判断. 旧 NFO 不是线索 (用户 12-19 定: 不能用来反查网上数据); hint 只取 variant 年份与条目自己已有的值.
        ``ambiguous`` 为真: 有兄弟条目却拿不出区分这一部片的线索, 调用方不能采用站点结果.
        """
        siblings = await self._repo.list_metadata_by_number(payload.number)
        if payload.variant:
            chosen = next((m for m in siblings if m.variant == payload.variant), None)
            if chosen is None:
                raise SiblingSelectionError(
                    f"{payload.number} 没有 variant 为 {payload.variant!r} 的条目 (可能已被删除或合并), 未新建条目"
                )
        elif len(siblings) < 2:
            return _Identified(siblings[0].variant if siblings else "", None, False)
        else:
            chosen = None
        if len(siblings) < 2:
            return _Identified(payload.variant, None, False)
        if chosen is None and file is not None and file.metadata_id is not None:
            chosen = next((m for m in siblings if m.id == file.metadata_id), None)
        if chosen is None:
            if file is not None:
                years = path_years(str(file.path))  # (fork) 文件本身的年份线索, 不读旧 NFO
                chosen = match_sibling(await self._attachable(siblings), next(iter(years))) if len(years) == 1 else None
            if chosen is None:
                chosen = next((m for m in siblings if m.variant == ""), None)
        if chosen is None:
            raise SiblingSelectionError(
                f"{payload.number} 的主条目已不存在, 同号还有 {len(siblings)} 个条目, 无法判断这是哪一部片, 需要指定年份"
            )
        variant = chosen.variant
        hint = self._build_hint(chosen, variant)
        current().info(
            "same number siblings",
            siblings=[m.variant for m in siblings],
            variant=variant,
            hint_year=hint.year if hint is not None else None,
        )
        return _Identified(variant, hint, hint is None or not can_distinguish(hint))

    async def _attachable(self, siblings: Sequence[Metadata]) -> list[Metadata]:
        """新文件可以自动归入的兄弟条目: 没绑任何文件的非主条目, 在同号还有未结的重复审核时不算 (拆分只在用户于
        审核页确认之后才生效, 这样的空条目可能是拆分进行中留下的, 不能让别的文件抢先归进去)."""
        empty = [
            meta
            for meta in siblings
            if meta.variant
            and meta.id is not None
            and not await self._repo.list_media_files(metadata_ids=[meta.id], limit=1)
        ]
        if not empty or not await self._repo.has_pending_duplicate_review([m.id for m in siblings if m.id is not None]):
            return list(siblings)
        skipped = {m.id for m in empty}
        return [m for m in siblings if m.id not in skipped]

    @staticmethod
    def _build_hint(chosen: Metadata, variant: str) -> SearchHint | None:
        """同号有兄弟条目时说明这次要的是哪一部片. 年份依次取: variant 是四位年份时的 variant (用户分别录入时填的),
        条目已有的发行年份; 片商 / 发行商 / 演员 / 标题取条目自己已有的值. 旧 NFO 不进线索 (用户 12-19 定)."""
        sources = chosen.field_sources or {}

        def own(name: str) -> bool:
            # (fork) 来源是旧 NFO 的已有值不是网上取到的, 不当线索 (用户 12-19 定: 本地 NFO 不能反查网上数据)
            return str(sources.get(name)) != str(SiteName.LOCAL_NFO)

        year: int | None = int(variant) if variant.isdigit() and len(variant) == 4 else None
        if year is None and own("release"):
            year = year_of(chosen.release)
        hint = SearchHint(
            year=year,
            studio=chosen.studio if own("studio") else None,
            publisher=chosen.publisher if own("publisher") else None,
            actors=tuple(chosen.actors) if own("actors") else (),
            title=chosen.title if own("title") else None,
        )
        return None if hint.is_empty else hint

    @staticmethod
    def _mark_actors_unknown(result: AggregateResult, locked: Collection[str]) -> None:
        """(fork) 名单为空时标明原因 (用户 12-17 定): 只有男演员 -> ``female_unknown`` (聚合已记); 其余 (网上一个站都没给名单) -> ``actors_unknown``."""
        name = str(MetadataField.ACTORS)
        if name in locked:
            return
        if name in result.field_notes:  # 旧 NFO 导入与聚合各记一次时去重; 已有 female_unknown 的不再标 actors_unknown
            notes = list(dict.fromkeys(result.field_notes[name]))
            if FEMALE_UNKNOWN_NOTE in notes:
                notes = [n for n in notes if n != ACTORS_UNKNOWN_NOTE]
            result.field_notes[name] = notes
        if any(not is_placeholder(a.name) for a in result.metadata.actors):
            return
        notes = result.field_notes.setdefault(name, [])
        if FEMALE_UNKNOWN_NOTE not in notes and ACTORS_UNKNOWN_NOTE not in notes:
            notes.append(ACTORS_UNKNOWN_NOTE)

    async def _unresolved_siblings(
        self, payload: ScrapePayload, file: MediaFile | None, variant: str, sb: Any
    ) -> TaskResult[ScrapeResult]:
        """(fork) 同号有兄弟条目、却拿不出区分这一部片的线索: 网上有候选, 只是分不出是哪一部, 不算「网上完全没有值」, 不能整份用旧 NFO
        (用户 12-19 定: 旧 NFO 不能代替网上的判断). 不请求任何来源、不写新取值 (库里已有的资料原样保留), 记一条身份冲突审核写明原因."""
        current().warning(
            "same number siblings can not be told apart, nothing written, identity review recorded",
            number=payload.number,
            variant=variant,
        )
        message = f"番号 {payload.number} 同号有多个条目, 无法确定这是哪一部片, 需要指定这部片的年份; 没有写入新取值, 已进身份冲突审核"
        bound = file if file is not None else await self._bound_file(payload.number, variant)
        meta = await self._repo.get_metadata_by_number(payload.number, variant)
        if sb is not None:
            sb.block("identity_review")
        elif bound is not None and bound.id is not None and meta is not None and meta.id is not None:
            seconds = await self._repo.copy_duration(bound.id)
            fd = (
                FileDuration(
                    seconds,
                    self._config.video_info.duration_tolerance_percent,
                    self._config.video_info.duration_tolerance_minutes,
                )
                if seconds
                else None
            )
            siblings = await self._repo.list_metadata_by_number(payload.number)
            with undecided_scope():
                report_undecided(
                    "same_number",
                    [
                        Candidate(
                            key=m.variant or "main",
                            runtime=None,
                            detail=f"{m.variant or '主条目'} / {m.release or '-'} / {m.title or '-'}",
                        )
                        for m in siblings
                    ],
                    fd,
                )
                finding = source_identity_finding(current_undecided(), seconds)
            # 这次没有查询任何站: 这个文件原有的站级待审原样保留, 只追加同号未定的结论 (不换掉它们).
            pending = await self._repo.get_identity_review_by_media(bound.id)
            kept = (
                site_part_of(pending)
                if pending is not None and pending.status is IdentityReviewStatus.PENDING
                else None
            )
            await update_identity(
                self._repo,
                bound.id,
                meta.id,
                site_finding=merge_site_findings(kept, finding),
                unverified_sites={str(row["site"]) for row in kept.differences if "site" in row} if kept else (),
            )
        return TaskResult(success=False, error=message)

    async def _fallback_local_nfo(
        self,
        query: SearchQuery,
        failed: AggregateResult,
        field_language: FieldLanguage,
        collector: ObservationCollector | None = None,
    ) -> AggregateResult:
        """全部站点都没有结果时, 以旧 NFO (local_nfo 站) 单站聚合; 没有该来源或无法读取 NFO 时原样返回."""
        crawlers = await self._factory.get_crawlers([SiteName.LOCAL_NFO])
        if not crawlers:
            return failed
        current().info("no site matched the hint, falling back to legacy nfo", number=query.number)
        fallback = await aggregate(
            query,
            crawlers,
            compile_priority([SiteName.LOCAL_NFO], {}, {}),
            field_language,
            None,
            multi_lang_sites=self._multi_language_sources,
            load_rules=self._load_rules,
            maker_lexicon=await self._maker_lexicon(),  # (fork)
            series_census=await self._series_census(),  # (fork)
        )
        if collector is not None:
            collector.absorb(fallback)  # 兜底没取到数据直接返回时, 这次兜底的尝试 (local_nfo 的 miss / 出错) 也要记
        if not fallback.raw:
            return failed
        fallback.failed_sites = [*failed.failed_sites, *fallback.failed_sites]
        # 线索对不上 / 前缀跳过 / 退回旧快照的记录要带过去: 库里这些站的旧快照据此标旧.
        fallback.clue_mismatch_sites = [*failed.clue_mismatch_sites, *fallback.clue_mismatch_sites]
        fallback.undecided_sites = [*failed.undecided_sites, *fallback.undecided_sites]
        fallback.skipped_by_prefix = [*failed.skipped_by_prefix, *fallback.skipped_by_prefix]
        fallback.stale_fallback_sites = [*failed.stale_fallback_sites, *fallback.stale_fallback_sites]
        fallback.frozen_sites = sorted({*failed.frozen_sites, *fallback.frozen_sites})
        fallback.circuit_skipped_sites = sorted({*failed.circuit_skipped_sites, *fallback.circuit_skipped_sites})
        fallback.skip_reasons = {**failed.skip_reasons, **fallback.skip_reasons}
        fallback.sites_queried = [*failed.sites_queried, *fallback.sites_queried]
        if fallback.metadata.actors and str(fallback.field_sources.get(MetadataField.ACTORS)) == str(
            SiteName.LOCAL_NFO
        ):
            # 名单只有旧 NFO 可依 (网上一个站都没有): 旧 NFO 不是可靠来源, 不写入名单 (留空), 转人工待审 (同 A17), 用户在界面上逐个决定.
            names = [a.name for a in fallback.metadata.actors]
            fallback.metadata.actors = []
            fallback.field_sources.pop(MetadataField.ACTORS, None)
            fallback.metadata.field_sources.pop(str(MetadataField.ACTORS), None)
            fallback.metadata.item_sources["actors"] = {}
            # (fork) 用户 12-17 定: 留空并标「演员不详」, 不再转待审 (旧 NFO 的名单不显示).
            fallback.field_notes.setdefault(str(MetadataField.ACTORS), []).append(ACTORS_UNKNOWN_NOTE)
            current().info("legacy nfo actors not adopted, marked unknown", number=query.number, dropped=len(names))
        return fallback

    @staticmethod
    def _other_film(result: AggregateResult) -> dict[str, MediaMetadata]:
        """被判为别的片 (排除 / held) 的站的快照: 旧 NFO 的值恰与它相同时不拿来补 (见 ``reconcile``)."""
        keys = {
            key
            for item in (*result.excluded_sources, *result.held_sources)
            for key in (item.get("cache_keys") or [item.get("site")])
            if isinstance(key, str)
        }
        out: dict[str, MediaMetadata] = {}
        for key in keys:
            snapshot = result.raw.get(key)
            if isinstance(snapshot, dict):
                try:
                    out[key] = MediaMetadata.model_validate(snapshot)
                except ValueError:
                    continue
        return out

    def _evidence(self, result: AggregateResult) -> dict[str, dict]:
        """拿各站快照互相印证 (旧 NFO 比对等) 用的 raw: 兜底站的快照只剩被采用的字段."""
        return evidence_raw(
            result.raw,
            result.field_sources,
            rescue_ids=self._rescue_sources,
            added_actors=result.actor_sources,
            final_actors=[a.name for a in result.metadata.actors],
        )

    async def _releasing_locks(self, payload: ScrapePayload, variant: str, db_data: Any) -> frozenset[str]:
        """带旧 NFO 的这次刮削写库前会解开的锁 (范围内没有用户证据的锁, 规划口径同 ``plan_lock_release``); 只读."""
        prior = db_data if db_data is not None else await self._repo.get_metadata_by_number(payload.number, variant)
        if prior is None or prior.id is None or not prior.locked_fields:
            return frozenset()
        scope = set(RECONCILE_FIELDS)
        if payload.reimport_reset and payload.reimport_fields:
            scope &= set(payload.reimport_fields)
        parts = PartsScope.of(payload)  # (fork)
        if parts.active:
            scope &= set(parts.fields)
        rows, _ = await self._repo.list_nfo_reviews(metadata_id=prior.id, limit=1000)
        released, _ = plan_lock_release(prior, [row.review for row in rows], scope)
        return frozenset(str(name) for name in released)

    async def _rescue_fields(
        self,
        number: str,
        variant: str,
        sites: Sequence[str],
        hot: HotSettings,
        db_data: Any,
        *,
        released: Collection[str] = (),
    ) -> dict[str, frozenset[MetadataField]]:
        """各兜底站这次允许补的字段: 来源声明的字段 (没声明 = 全部) 减去 ``field_blacklist`` 里列了该站的字段, 再减去条目 (同号兄弟条目按 ``variant`` 取) 的锁定字段 (``released`` 是这次写库前会解开的锁, 不算).

        一个字段都不剩的站不进结果 (不请求).
        """
        if not sites:
            return {}
        existing = db_data if db_data is not None else await self._repo.get_metadata_by_number(number, variant)
        locked = {
            MetadataField(name)
            for name in (existing.locked_fields if existing is not None else ())
            if name in MetadataField._value2member_map_ and name not in released
        }
        out: dict[str, frozenset[MetadataField]] = {}
        for site in sites:
            base = self._rescue_field_limits.get(site) or frozenset(ALL_FIELDS)
            banned = {f for f, listed in hot.scraping.field_blacklist.items() if site in {str(x) for x in listed}}
            fields = base - banned - locked
            if fields:
                out[site] = fields
        return out

    async def _restore_tags(
        self, result: AggregateResult, hot: HotSettings, decisions: Mapping[str, SpanDecision] | None = None
    ) -> TagRestore | None:
        """按设置补回来源站整词删掉的敏感类别 (见 ``aggregate/unmask_tags.py``), 在类别收敛之前. 出错只记警告, 标签不动.

        ``unmask.tag_exclude_sources`` 里的来源不当证据 (按来源撤回); ``decisions`` 是这部按类别代码的人工判定.
        """
        if not (hot.unmask.enabled and hot.unmask.tags):
            return None
        excluded = set(hot.unmask.tag_exclude_sources)
        others = {
            key: names
            for key, names in source_tags(result.raw, result.field_sources.get(MetadataField.TAGS)).items()
            if base_site(key) not in excluded
        }
        if not others:
            return None
        target = hot.scraping.field_language.get(MetadataField.TAGS) or DEFAULT_TAG_TARGET
        names = [*result.metadata.tags, *(name for tags in others.values() for name in tags)]
        try:
            codes = await GenreCanonService(self._repo, target, [hot.nfo.tags, NfoConfig().tags]).codes(names)
        except Exception as e:
            current().warning("censored tag restore failed, tags unchanged", error=str(e))
            return None
        restore = restore_censored_tags(result.metadata.tags, others, codes, load_lexicon(), decisions)
        if restore is None:
            return None
        result.metadata.tags = restore.tags
        current().info(
            "censored tags restored",
            added=[item.tag for item in restore.items if item.status is UnmaskStatus.APPLIED],
            review=restore.pending,
        )
        return restore

    async def _llm_unmask(
        self,
        result: AggregateResult,
        unmasked: list[FieldUnmask],
        hot: HotSettings,
        number: str,
        metadata_id: int | None = None,
        fresh: Sequence[FieldUnmask] = (),
    ) -> list[FieldUnmask]:
        """规则与同片证据都定不下、候选不止一个的打码处, 问已配置的大模型 (见 ``aggregate/unmask_llm.py``).

        按各候选的把握度与 ``unmask.min_confidence`` 定 (``unmask_llm.pick``); 没配大模型、请求失败时这些处仍待审.
        采用的答案同步改写本次的取值与判定记录 (``method=llm``, 记把握度与理由). 库里这部当前记录里同一原文、同一处、选的字仍在
        候选里的大模型答案直接沿用, 不再重问 (重刮结果不会来回变).
        """
        asker = self._adjudicator
        if not (hot.unmask.enabled and unmasked):
            return unmasked
        if not isinstance(asker, UnmaskAsker):
            # 没配大模型: 离线里记下仍要模型 (采用时不写打码值, 自动补算等模型配好), 库里已填的旧字保留
            min_fill = hot.unmask.min_fill_confidence
            if count_askable(reopen_held(unmasked, fresh, min_fill), min_fill):  # 沿用着旧字、待模型复核的处也算
                _note_unmask_needed()
            return unmasked
        try:
            prior = await self._prior_unmask(metadata_id)
            scope = current_scope()
            done, stats = await resolve_with_llm(
                asker,
                number,
                result.metadata.title or "",
                unmasked,
                hot.unmask.min_confidence,
                prior,
                min_fill=hot.unmask.min_fill_confidence,
                fresh=fresh,
                reask=scope is not None and scope.force,
            )
        except Exception as e:
            current().warning("llm unmask failed, spans stay pending", error=str(e)[:300])
            _note_unmask_needed()
            return unmasked
        for before, after in zip(unmasked, done, strict=True):
            if after.restored != before.restored:
                set_field_value(result.metadata, after.field, after.restored)
        if stats.failed:
            _note_unmask_needed()
        if stats.asked:
            current().info(
                "llm unmask adjudicated",
                asked=stats.asked,
                cached=stats.cached,
                adopted=stats.adopted,
                failed=stats.failed,
            )
        return done

    async def _word_unmask(self, result: AggregateResult, unmasked: list[FieldUnmask]) -> list[FieldUnmask]:
        """(fork) 全库人工判定 (``aggregate/unmask_word.py``) 套到还待审的处, 本次取值同步改; 单部判定已在 ``_unmask`` 里先套."""
        if not any(record.pending for record in unmasked):
            return unmasked
        done = apply_word_decisions(unmasked, await self._repo.list_unmask_word_decisions())
        for before, after in zip(unmasked, done, strict=True):
            if after.restored != before.restored:
                set_field_value(result.metadata, after.field, after.restored)
        return done

    async def _keep_filled(
        self, result: AggregateResult, unmasked: list[FieldUnmask], metadata_id: int | None
    ) -> list[FieldUnmask]:
        """(fork) 库里已经填好的处不因规则改了退回打码 (见 ``unmask_word.keep_filled``), 本次取值同步改."""
        if not unmasked:
            return unmasked
        words = await self._repo.list_unmask_word_decisions()
        done = keep_filled(unmasked, await self._prior_unmask(metadata_id), words)
        for before, after in zip(unmasked, done, strict=True):
            if after.restored != before.restored:
                set_field_value(result.metadata, after.field, after.restored)
        return done

    async def _prior_unmask(self, metadata_id: int | None) -> list[FieldUnmask]:
        """库里这部当前的打码还原记录 (取大模型答案的缓存用); 读不出的记录跳过."""
        if metadata_id is None:
            return []
        out: list[FieldUnmask] = []
        for row in await self._repo.list_unmask_records(metadata_id):
            try:
                out.append(
                    FieldUnmask(
                        field=row.field,
                        original=row.original,
                        restored=row.restored,
                        spans=[UnmaskSpan.model_validate(item) for item in row.spans],
                    )
                )
            except ValueError:
                continue
        return out

    async def _series_catalog_name(self, raw: Mapping[str, Mapping[str, object]]) -> str:
        """(fork) 这部片的 DMM 系列号在系列目录里记的 mgstage 系列名 (打码的系列名没有同片官方明文时用); 没有为空."""
        dmm_series_id = dmm_series_id_of(raw)
        return await self._repo.series_catalog_mgstage_name(dmm_series_id) if dmm_series_id else ""

    @staticmethod
    def _unmask(
        result: AggregateResult, hot: HotSettings, decisions: Decisions | None = None, catalog_name: str = ""
    ) -> list[FieldUnmask]:
        """按设置就地还原标题、系列、简介原文里的打码, 返回每个字段的判定 (关闭时为空, 写库时清掉旧记录)."""
        if not hot.unmask.enabled:
            return []
        unmasked = unmask_metadata(
            result.metadata, result.raw, _unmask_options(hot), decisions=decisions, catalog_name=catalog_name
        )
        if unmasked:
            spans = [span for item in unmasked for span in item.spans]
            current().info(
                "masked words restored",
                fields=[str(item.field) for item in unmasked],
                applied=sum(1 for span in spans if span.status is UnmaskStatus.APPLIED),
                review=sum(1 for span in spans if span.status is UnmaskStatus.REVIEW),
            )
        return unmasked

    def _note_translation_health(self, failures: Sequence[TranslationFailure], *, succeeded: bool, number: str) -> None:
        """翻译服务连续不可用时只记汇总 error (首次与其后每隔一段), 恢复时记一条 info; 逐部的失败已在各自任务结果里.

        只有真正发出 LLM 请求并成功 (``succeeded``) 才清零计数: 本部没发出请求 (缓存命中、原文已是目标语言、
        标题取自旧 NFO) 不改计数, 合并请求里原因未知的失败也不算成功.
        """
        unavailable = [f for f in failures if f.kind in UNAVAILABLE_KINDS]
        if not unavailable:
            if succeeded:
                if self._unavailable_streak >= UNAVAILABLE_STREAK_FIRST:
                    logger.info("translation service reachable again", failed_scrapes=self._unavailable_streak)
                self._unavailable_streak = 0
            return
        self._unavailable_streak += 1
        streak = self._unavailable_streak
        if streak == UNAVAILABLE_STREAK_FIRST or (
            streak > UNAVAILABLE_STREAK_FIRST and streak % UNAVAILABLE_STREAK_LOG_EVERY == 0
        ):
            first = unavailable[0]
            logger.error(
                "translation service unavailable, scraped films keep original text",
                consecutive_scrapes=streak,
                kind=str(first.kind),
                status_code=first.status_code,
                number=number,
            )

    async def _release_stale_locks(
        self,
        number: str,
        variant: str,
        new: AggregatedMetadata,
        field_language: FieldLanguage,
        translator: Translator | None,
        scope: Collection[str] | None = None,
    ) -> None:
        """解开已锁字段里确认过时的值的锁, 让本次规则算出的值写入; 其余锁一概不动.

        - 标题 (没有用户证据的锁: 不在 ``user_locked_fields``、来源不是手动写入、没有 ``MANUAL`` 判定行): 目标语言是日文, 本次标题是有假名的日文, 而库里的标题带解码替换字符 / 只可能是中文的写法 / 恰是翻译缓存里某条标题译文:
          这是旧译文, 不是用户改的. 用户手改的纯汉字日文标题三条都不满足, 保持锁定.
        ``scope`` 给了 (重导限定字段) 时只解范围内的字段, 范围外的锁一概不动.
        """
        existing = await self._repo.get_metadata_by_number(number, variant)
        if existing is None or existing.id is None or not existing.locked_fields:
            return
        stale: set[str] = set()
        old_title = existing.title or ""
        rows, _ = await self._repo.list_nfo_reviews(metadata_id=existing.id, limit=1000)
        mine = user_locked(existing, [row.review for row in rows])
        if (
            str(MetadataField.TITLE) in existing.locked_fields
            and str(MetadataField.TITLE) not in mine
            and (existing.field_sources or {}).get(str(MetadataField.TITLE)) != MANUAL_FIELD_SOURCE
            and field_language.get(MetadataField.TITLE) == Language.JP
            and old_title
            and new.title
            and has_kana(new.title)
            and not is_garbled(new.title)
            and await self._is_old_translation(old_title, translator)
        ):
            stale.add(str(MetadataField.TITLE))
        if scope is not None:
            stale &= set(scope)
        if not stale:
            return
        # 写事务里重读锁与用户证据再解: 到这里为止用户可能又加了锁 (或把旧锁标成了用户锁), 不能拿开头读到的集合整体覆盖.
        released = await self._repo.release_stale_locks(existing.id, {MetadataField(name) for name in stale})
        if released:
            current().info("stale locks released", metadata_id=existing.id, fields=sorted(released))

    @staticmethod
    async def _is_old_translation(title: str, translator: Translator | None) -> bool:
        if is_garbled(title) or looks_chinese_not_japanese(title):
            return True
        return isinstance(translator, TranslationOutputs) and await translator.is_cached_output(
            title, MetadataField.TITLE
        )

    async def _import_nfo_snapshot(
        self,
        number: str,
        variant: str,
        result: AggregateResult,
    ) -> SnapshotImport | None:
        """没读旧 NFO 文件的刮削: 用库里这部片存下的旧 NFO 快照 (``raw["local_nfo"]``) 走与带文件导入同一套兜底, 改写 ``result``.

        (fork, 2026-12-19) 旧 NFO 不是可信来源: 只有网上完全没有值的字段取快照的值 (来源记旧 NFO), 两边都有值一律取网上的, 不比对、不问大模型、
        不留判定行; 库里已有的旧判定行在写库时按新规则结案 (``replace_nfo_reviews``). 用户锁着的字段不进兜底 (值写不进去).
        快照里的内部标记 (``_stale`` 等) 不进比对; 快照原样留在库里, 不因这次没读文件而丢. 没有快照返回 ``None``.

        兜底在 ``result.metadata`` 的深拷贝上做, 成功才换回去; 出错 (``outcome`` 为 ``None`` 的返回) 时 ``result`` 保持原样,
        只补上网上没有值、只有旧 NFO 有值的字段 (来源记旧 NFO).
        """
        prior = await self._repo.get_metadata_by_number(number, variant)
        snapshot = (prior.raw or {}).get(NFO_SOURCE) if prior is not None else None
        if prior is None or prior.id is None or not isinstance(snapshot, Mapping):
            return None
        try:
            nfo = MediaMetadata.model_validate(
                {key: value for key, value in snapshot.items() if not key.startswith("_")}
            )
        except ValueError:
            current().warning("stored legacy nfo snapshot unusable", number=number, exc_info=True)
            return None
        old_rows = [row.review for row in (await self._repo.list_nfo_reviews(metadata_id=prior.id, limit=1000))[0]]
        frozen = {field for field in map(_lock_field, user_locked(prior, old_rows)) if field is not None}
        working = copy.deepcopy(result.metadata)
        try:
            comparisons, outcome = await self._fallback_from_nfo(
                nfo,
                working,
                self._evidence(result),
                skip=frozen,
                written=written_raw(result.raw),
                adopted=await self._repo.approved_costar_names(prior.id),
                other_film=self._other_film(result),
                fill_sites=result.evidence_fill_sites,
            )
        except Exception:
            current().warning("legacy nfo snapshot fallback failed, plain scrape", number=number, exc_info=True)
            try:
                self._fill_from_snapshot(result, nfo, frozen)
            except Exception:
                # 退路自己也出错: 不补值, 等于普通刮削; 不能让整次刮削失败.
                current().warning("legacy nfo snapshot fill failed, plain scrape", number=number, exc_info=True)
            result.raw[NFO_SOURCE] = nfo.model_dump()
            return SnapshotImport(outcome=None)
        for column in dataclasses.fields(working):
            setattr(result.metadata, column.name, getattr(working, column.name))
        result.raw[NFO_SOURCE] = nfo.model_dump()
        result.field_sources.update(result.metadata.field_sources)
        current().info(
            "legacy nfo snapshot applied",
            filled_from_nfo=[str(c.field) for c in comparisons if c.verdict is Verdict.NFO_ONLY],
            old_reviews=len(old_rows),
        )
        return SnapshotImport(outcome=outcome)

    def _fill_from_snapshot(self, result: AggregateResult, nfo: MediaMetadata, skip: Collection[MetadataField]) -> None:
        """兜底出错时的退路: 只把网上没有值、只有旧 NFO 有值的字段补上 (用户锁着的字段不碰)."""
        site_raw = self._evidence(result)
        site_results = {key: MediaMetadata.model_validate(value) for key, value in site_raw.items()}
        comparisons = reconcile(
            nfo,
            result.metadata if site_raw else None,
            site_results,
            self._other_film(result),
            result.evidence_fill_sites,
        )
        for c in comparisons:
            if c.verdict is Verdict.NFO_ONLY and c.field not in skip:
                if c.field is MetadataField.ACTORS:
                    # 旧 NFO 的演员不采用 (与 ``fill_missing`` 同一处理): 名单留空, 标「演员不详」.
                    notes = result.field_notes.setdefault(str(MetadataField.ACTORS), [])
                    if ACTORS_UNKNOWN_NOTE not in notes and FEMALE_UNKNOWN_NOTE not in notes:
                        notes.append(ACTORS_UNKNOWN_NOTE)
                    continue
                fill_from_nfo(result.metadata, c)
        result.field_sources.update(result.metadata.field_sources)

    async def _fallback_from_nfo(
        self,
        nfo: MediaMetadata,
        metadata: AggregatedMetadata,
        site_raw: dict[str, dict],
        *,
        skip: Collection[MetadataField] = (),
        written: Mapping[str, Mapping[str, Any]] | None = None,
        adopted: Collection[str] = (),
        other_film: Mapping[str, MediaMetadata] | None = None,
        fill_sites: Mapping[str, Sequence[str]] | None = None,
    ) -> tuple[list[FieldComparison], ImportOutcome]:
        """旧 NFO 兜底 (只在网上完全没有值时取旧 NFO, 见 ``legacy_nfo.fill_missing``), 并改写 ``metadata``; 返回 (比对, 结果).

        (fork, 2026-12-19) 旧 NFO 不是可信来源: 这里没有「比谁对」: 不问大模型、不转人工、不留判定行; 身份也不看它 (``aggregate.identity`` 只看站与站之间
        和文件片长). 两边都有演员名单时名单只取网上的 (只在旧 NFO 里的人不留), 网上名单按 ``actor_online.online_only_decision`` 整理 (括号旧名、各站写法取多数).
        ``skip`` 里的字段 (用户锁着, 值写不进去) 不碰. ``adopted`` 是用户在共演待审里采纳过的名字: 用户的决定, 旧 NFO 里写着的这些人并进名单
        (有男性证据的不补, 留说明). ``written`` 是各站快照的原始写法 (``written_raw``, 含兜底站没被采用的), 缺省退回 ``site_raw``.
        """
        online_found = bool(site_raw)
        site_results = {key: MediaMetadata.model_validate(value) for key, value in site_raw.items()}
        comparisons = reconcile(nfo, metadata if online_found else None, site_results, other_film, fill_sites)
        outcome = fill_missing(metadata, comparisons, skip)
        if MetadataField.ACTORS in skip or not online_found:
            return comparisons, outcome
        ctx = RuleContext(
            genders_from_raw(site_raw),
            actor_key_ids=self._repo.actor_ids_by_match_key,
            actor_identity=self._load_actor_identity,
            actor_males=self._repo.actor_male_names,
        )
        site_lists = {key: [a.name for a in item.actors] for key, item in site_results.items() if key != NFO_SOURCE}
        written_lists = (
            {
                key: [a.get("name", "") if isinstance(a, Mapping) else str(a) for a in snap.get("actors") or []]
                for key, snap in written.items()
                if key != NFO_SOURCE
            }
            if written is not None
            else None
        )
        notes = outcome.field_notes.setdefault(str(MetadataField.ACTORS), [])
        actor_c = next(
            (
                c
                for c in comparisons
                if c.field is MetadataField.ACTORS and c.verdict in (Verdict.CONFLICT, Verdict.AGREE)
            ),
            None,
        )
        if actor_c is not None:
            online_only = await online_only_decision(actor_c, ctx, site_lists, written_lists=written_lists)
            if online_only is not None:
                # 名单按网上定 (整理括号旧名与各站写法); 旧 NFO 里只有它写过的人不留. 取值沿用网上同名项的性别.
                set_field(metadata, MetadataField.ACTORS, online_only.online)
                notes.extend(online_only.notes)
        if adopted:
            full_nfo_names = [a.name for a in nfo.actors]
            males = await male_actor_names(full_nfo_names, ctx)
            before = [a.name for a in metadata.actors]
            extra, blocked = adopted_extras(adopted, full_nfo_names, males, before)
            metadata.actors = [*metadata.actors, *(FilmActor(name=n) for n in extra)]
            notes.extend(f"{NOTE_ADOPTED}:{n}" for n in extra)
            notes.extend(f"{NOTE_ADOPTED_MALE}:{n}" for n in blocked)
        if not notes:
            outcome.field_notes.pop(str(MetadataField.ACTORS), None)
        return comparisons, outcome

    async def _adopted_costars(self, number: str, variant: str, db_data: Any) -> list[str]:
        """用户在共演待审里采纳过的名字 (这部片还没入库时没有)."""
        existing = db_data if db_data is not None else await self._repo.get_metadata_by_number(number, variant)
        if existing is None or existing.id is None:
            return []
        return await self._repo.approved_costar_names(existing.id)

    @staticmethod
    def _add_duplicate_costars(result: AggregateResult, outcome: ImportOutcome | None) -> None:
        """共演待审的收尾 (名单里已有的清掉、采纳过的标已补入).

        (fork) 不再把「疑似同一人而没并进名单的旧 NFO 演员」记成共演待审 (``duplicate_suspect``, Q207 同批用户定): 旧 NFO 不是可靠来源,
        不进待审, 这类人照旧不并进名单. 已有的 ``duplicate_suspect`` 行: 共演重审一律撤回 (``rejudge/costar.py``); 在重审撤回之前用户
        采纳过的, 采纳仍照旧生效 (下面按用户采纳补进名单、记录表保留), 只是不会再产生新的."""
        # (fork) 第六批 D 路: 共演待审是聚合阶段 (名单还没并入旧 NFO 的人) 记的; 导入之后他已经在最终名单里 (旧 NFO 里也有他) 的, 补他进名单
        # 什么都不会改变, 待审没有可定的事 (HUNT-978 的「鶴田かな」: avbase 列了她, 名单后来由旧 NFO 并进了她), 这里清掉.
        ScrapeHandler._drop_listed_costars(result)
        if outcome is None:
            return
        # (fork) 共演待审: 用户采纳过、聚合时来源里找不到的人 (``source_gone``): 如果他在旧 NFO 名单里, 导入这一步已经把他补进了最终名单
        # (``adopted:<名字>``), 他其实在名单里. 聚合发生在导入之前, 看不到旧 NFO 补的人, 这里改回 ``adopted`` (界面的「已补入」才是真的).
        added = [
            n.split(":", 1)[1]
            for n in outcome.field_notes.get(str(MetadataField.ACTORS), [])
            if n.startswith(f"{NOTE_ADOPTED}:")
        ]
        if not added:
            return
        listed = is_adopted(added)
        for entry in result.costars:
            if (
                entry.get("status") == str(CostarStatus.SOURCE_GONE)
                and entry.get("reason") == str(CostarReason.APPROVED)
                and listed(entry["name"])
            ):
                entry["status"] = str(CostarStatus.ADOPTED)

    async def _settle_recompute(
        self, metadata_id: int, *, images_redone: bool = False, images_queued: Collection[str] | None = None
    ) -> None:
        """(fork) 这部片的「重算有差异」记成现在的实情; 第二层写不进只记日志."""
        try:
            stored = await self._repo.get_metadata(metadata_id)
            store = lineage_runtime.get_store()
            if stored is None or store is None:
                return
            from .recompute import (  # 该模块引用本模块
                _legacy_review_fields_of,
                _missing_edition_review,
                _pending_costars_of,
                _stale_costar_names_of,
                _stale_hashes,
            )

            sources = sources_runtime.get_store()
            await settle_adopted(
                store,
                stored,
                legacy_reviews=await _legacy_review_fields_of(self._repo, metadata_id),
                missing_edition_reviews=await _missing_edition_review(self._repo, stored, self.edition_tolerance()),
                stale_costars=await _stale_costar_names_of(self._repo, metadata_id),
                pending_costars=await _pending_costars_of(self._repo, metadata_id),  # (fork)
                stale_hashes=None if sources is None else await _stale_hashes(self._repo, stored, sources),
                unmask_records={str(r.field): list(r.spans) for r in await self._repo.list_unmask_records(metadata_id)},
                images_redone=images_redone,
                images_queued=images_queued,
            )
        except Exception:
            current().exception("recompute result not settled", metadata_id=metadata_id)

    def edition_tolerance(self) -> EditionTolerance:
        """(fork) 现行设置里的版次容差."""
        return EditionTolerance.from_settings(self._hot().video_info)

    async def _sync_rule_reviews(
        self,
        meta: Metadata,
        result: AggregateResult,
        held_by_lock: Collection[Any],
        preserved_by_scope: Collection[Any],
        scope: Any,
    ) -> None:
        """(fork) 聚合规则转人工审的字段 (发售日单一来源、版次待定) 落成待审行; 没有旧 NFO 也建, 这次不再成立的旧规则行撤掉."""
        if meta.id is None:
            return
        locked = {str(name) for name in meta.locked_fields}
        skip = {
            MetadataField(str(name))
            for name in (*held_by_lock, *preserved_by_scope, *(scope.keep_fields if scope.active else ()))
            if str(name) in _RULE_REVIEW_FIELDS
        }
        skip |= {
            f
            for f in (MetadataField.RELEASE, MetadataField.TITLE, MetadataField.ACTORS, MetadataField.SERIES)
            if str(f) in locked
        }
        reviews = [
            NfoFieldReview(
                metadata_id=0,
                field=MetadataField(item["field"]),
                status=NfoReviewStatus.PENDING,
                choice=None,
                nfo_value=item["alternative"],
                online_value=item["value"],
                evidence=dict(item["evidence"]),
                confidence=None,
                reason=item["reason"],
            )
            for item in result.rule_reviews
        ]
        if any(MetadataField(item["field"]) is MetadataField.TITLE for item in result.rule_reviews):
            # (fork) 用户手动选过版本的不再建版次待审; 版次冲突那一类, 已有待处理的「片长不符」审核时也不建.
            if await self._repo.get_release_version_choice(meta.id) is not None:
                reviews = [r for r in reviews if not _edition_review(r)]
            elif await pending_duration_review(self._repo, meta.id):
                reviews = [r for r in reviews if not (_edition_review(r) and FILE_CONFLICT_TEXT in r.reason)]
        await self._repo.sync_rule_reviews(
            meta.id,
            reviews,
            managed=(MetadataField.RELEASE, MetadataField.TITLE, MetadataField.ACTORS, MetadataField.SERIES),
            skip=skip,
        )

    @staticmethod
    def _rejudge_conflict(result: AggregateResult, old_raw: Mapping[str, Any]) -> list[str]:
        """离线重判 (``rejudge_identity_marks``) 的保险: 重判后作品身份字段 (标题 / 片商 / 发行日 / 片长) 的来源成了原本带 excluded / held
        标记的站, 或见证失信 (``DISCREDITED``) 而旧标记带日期 / 片长的硬维度冲突时, 返回原因 (空表示没有冲突)."""
        # (fork) 只靠旧 NFO 判出来的旧标记 (``is_nfo_witness_mark``; 用户 12-19 定: 旧 NFO 不参与身份判断): 视为作废, 不计入保险,
        # 重判后不再被它挡回. 旧 NFO 与网上的站一起判的 (27ID-009 的 javdb) 站与站之间的冲突仍在, 照旧计入. 见 ``_voided_witness_marks``.
        # 兜底站的没记依据的旧格式标记 (``is_legacy_mark``) 同样不计入, 否则标题 / 发行日一取自该站就整部退回, 永远清不掉.
        # 主站 (javdb / dmm / mgstage 等) 的旧格式标记照旧挡: 它们的排除可能是对的 (27ID-009 的形状).
        # (fork) 规则改动后与冲突各站都不再判为不同片的主站标记 (``void_rule_marks``, VDD-002 的 dmm) 同样作废, 不计入保险.
        void = void_rule_marks(old_raw)
        marked = {
            key.split(":", 1)[0]: snap[IDENTITY_MARK]
            for key, snap in old_raw.items()
            if key not in void
            and isinstance(snap, Mapping)
            and isinstance(snap.get(IDENTITY_MARK), Mapping)
            and snap[IDENTITY_MARK].get("state") in ("excluded", "held")
            and not is_nfo_witness_mark(snap[IDENTITY_MARK])
            and not (base_site(key) in RESCUE_SOURCE_IDS and is_legacy_mark(snap[IDENTITY_MARK]))
        }
        if not marked:
            return []
        reasons: list[str] = []
        for name in ("title", "studio", "release", "runtime"):
            source = result.field_sources.get(name)
            if source and str(source).split(":", 1)[0] in marked:
                reasons.append(f"{name} 取自原本被 {marked[str(source).split(':', 1)[0]].get('state')} 的站 {source}")
        witness = result.witness or {}
        if str(witness.get("decision")) == str(WitnessDecision.DISCREDITED) and any(
            {"date", "runtime"} & set(mark.get("dimensions") or ()) for mark in marked.values()
        ):
            reasons.append("见证失信, 而旧标记带日期 / 片长冲突")
        return reasons

    @staticmethod
    def _voided_witness_marks(old_raw: Mapping[str, Any], judged: Collection[str] | None = None) -> list[str]:
        """旧标记里掺了旧 NFO 当证人的 (``is_nfo_tainted_mark``, 排除 / 搁置; 含旧 NFO 与别的站一起判的) 的站: 采用时标记要改写 (按这次的判定,
        或只去掉旧 NFO 这个依据, 见 ``_witness_free_marks``). 只靠旧 NFO 判的整条作废, 不挡重判 (``_rejudge_conflict``)."""
        return sorted(
            key
            for key, snap in old_raw.items()
            if isinstance(snap, Mapping)
            and (judged is None or key in judged)  # (fork) 这次没重新判的站 (如过期的兜底站) 旧标记没被改写, 不算
            and isinstance(snap.get(IDENTITY_MARK), Mapping)
            and snap[IDENTITY_MARK].get("state") in ("excluded", "held")
            and is_nfo_tainted_mark(snap[IDENTITY_MARK])
        )

    @staticmethod
    def _witness_free_marks(old_raw: Mapping[str, Any], result: AggregateResult) -> dict[str, dict[str, Any]]:
        """(fork) 离线采用时照旧沿用的旧标记 (重判冲突退回旧标记, 这个站没重新判) 里, 旧 NFO 与别的站一起判的那些: 快照原样, 标记去掉旧 NFO 这个依据.

        只看这次没发请求、库里快照整份保留的站 (``frozen_sites``); 别的 (不在路由里的兜底站等) 标记没人改写, 也不列进 ``_voided_witness_marks``."""
        frozen = set(result.frozen_sites)
        out: dict[str, dict[str, Any]] = {}
        for key, snap in old_raw.items():
            if key in result.raw or key in result.identity_raw or base_site(key) not in frozen:
                continue
            mark = snap.get(IDENTITY_MARK) if isinstance(snap, Mapping) else None
            if (
                isinstance(mark, Mapping)
                and mark.get("state") in ("excluded", "held")
                and is_nfo_tainted_mark(mark)
                and not is_nfo_witness_mark(mark)
            ):
                out[key] = {**snap, IDENTITY_MARK: without_nfo_witness(mark)}
        return out

    @staticmethod
    def _not_aggregated(raw: Mapping[str, Any], result: AggregateResult, *, rejudged: bool = False) -> dict[str, str]:
        """沙盒里有快照、却没进聚合 (``result.raw`` 里没有) 的站 → 原因: 带 ``_identity`` 标记的写 ``identity:<state>`` (重判开着时是**新判定**的状态, 取自 ``result.identity_raw``, 旧标记已作废;
        站在 ``excluded`` / ``held`` 里另有详情), 带 ``_stale`` 标记的 (同号分不清 / 线索对不上 / 失败冷却) 写 ``stale:<原因>``."""
        out: dict[str, str] = {}
        for key, snap in raw.items():
            if key in result.raw or not isinstance(snap, Mapping):
                continue
            mark = snap.get(IDENTITY_MARK)
            new = result.identity_raw.get(key)
            if new is not None and IDENTITY_MARK in new:
                out[key] = f"identity:{new[IDENTITY_MARK].get('state') or 'unknown'}"
            elif (
                new is None  # (fork) 不带标记的 = 旧格式标记重判放行, 按没标记看
                and isinstance(mark, Mapping)
                and is_identity_marked(snap)
                and (not rejudged or base_site(key) in RESCUE_SOURCE_IDS)
            ):  # 重判开着时旧标记作废, 但兜底站不重判, 仍挡在聚合外
                out[key] = f"identity:{mark.get('state') or 'unknown'}"
            elif (reason := stale_reason(snap)) is not None:
                out[key] = f"stale:{reason}"
        return out

    @staticmethod
    def _drop_listed_costars(result: AggregateResult) -> None:
        """待审的共演里名字 (规范化后) 已在最终名单里的, 不记 (用户采纳 / 撤回过的行由记录表保留, 不受影响). 同名异人的指认待审
        (``identity_ambiguous``: 人已在名单里, 问的是挂哪个实体) 与当初凭资料页补进、这次撤下待定的 (``page_unmatched_listed``) 照记."""
        listed = [key for actor in result.metadata.actors for key in name_keys(actor.name)]
        if not listed or not result.costars:
            return
        known = set(listed)
        result.costars = [
            entry
            for entry in result.costars
            if not (
                entry.get("status") == str(CostarStatus.PENDING)
                and entry.get("reason")
                not in (
                    str(CostarReason.DUPLICATE_SUSPECT),
                    str(CostarReason.IDENTITY_AMBIGUOUS),
                    str(CostarReason.PAGE_UNMATCHED_LISTED),
                )
                and name_keys(entry["name"]) & known
            )
        ]

    @staticmethod
    def _stale_plan(
        result: AggregateResult,
        route: Sequence[Any],
        rescue: Sequence[Any],
        ambiguous: bool,
        stamp: datetime,
        *,
        nfo_attempted: bool,
        nfo_from_snapshot: bool = False,
        cache_only: Collection[str] = (),
    ) -> StalePlan:
        """本次没带来新快照的站怎么处理: 失败 / 前缀跳过 / 线索对不上标明确原因; 缓存命中的原样保留; 其余按没查记."""
        outcomes = current().site_outcomes()
        marks = stale_marks(
            result.failed_sites,
            outcomes,
            skipped_by_prefix=result.skipped_by_prefix,
            clue_mismatch=result.clue_mismatch_sites,
            undecided=result.undecided_sites,
            fallback_sites=result.stale_fallback_sites,
            at=stamp,
        )
        # local_nfo 不是网站, 不按路由判「没查」: 只有这次确实去读了旧 NFO、却没读到时才标旧; 不带文件的刮削保持原样.
        if nfo_attempted and (NFO_SOURCE not in result.raw or nfo_from_snapshot):
            marks[NFO_SOURCE] = {"at": stamp.isoformat(), "reason": REASON_NFO_NOT_FOUND}
        # (fork, Q329) 没发请求的兜底站 (兜底没触发) 与只读快照的站 (``cache_only``): 快照原样保留, 不能记成「没抓」
        asked = {row.site.split(":", 1)[0] for row in outcomes}
        unasked = (
            set() if ambiguous else {str(site).split(":", 1)[0] for site in (*rescue, *cache_only)} - asked - set(marks)
        )
        return StalePlan(
            at=stamp.isoformat(),
            marks=marks,
            retained_sites=set(result.stale_fallback_sites),
            frozen_sites={*result.frozen_sites, *unasked},
            exempt_sites=() if nfo_attempted else (NFO_SOURCE,),
            rejudged_sites=set(result.rejudged_keys),  # (fork)
            default_reason=REASON_AMBIGUOUS if ambiguous else "not_fetched",
            routed_sites=None if ambiguous else {str(site).split(":", 1)[0] for site in (*route, *rescue)},
            untouched_sites={row.site for row in outcomes if row.outcome is SiteOutcomeKind.CACHE_HIT},
        )

    async def _import_legacy_nfo(
        self,
        number: str,
        video_path: str,
        result: AggregateResult,
        *,
        collector: ObservationCollector | None = None,
    ) -> tuple[LegacyNfoSummary, ImportOutcome] | str:
        """读旧 NFO 并就地改写 ``result``: 只补网上完全没有值的字段 (来源记旧 NFO), NFO 快照并入 ``raw``.

        (fork, 2026-12-19) 旧 NFO 不是可信来源 (用户): 只兜底, 不与网上值比谁对、不问大模型、不转人工; 也不参与身份判断 (A1).
        视频旁的 NFO 是 Amane 自己写的 (``is_own_output``, 成果清单里同哈希) 时整份不读、不比对、不导入 (拿自己写的结果当来源会回灌).

        找不到或解析失败时返回原因, 本次按普通刮削处理. 网上没有任何结果时全部字段取 NFO.

        ``collector`` 给出时把这次读文件记进第一层: 解析成功追加 ``local_nfo`` 观测 (载荷与写进 ``raw`` 的同一份, 带文件页),
        找不到 / 解析失败 / 自己写的追加一条尝试 (``nfo_not_found`` / ``nfo_unparsable`` / ``own_output``).
        """
        rec = current()
        read_at = datetime.now(UTC)
        try:
            found = await find_legacy_nfo(Path(video_path), number)
        except OSError as exc:  # (fork) 读不出记成出错, 不记「没找到」
            rec.warning("legacy nfo unreadable", video=video_path, error=str(exc))
            if collector is not None:
                collector.add_attempt(
                    FetchAttempt(key=NFO_SOURCE, outcome="error", fetched_at=read_at, reason="nfo_unreadable")
                )
            failures.note("legacy_nfo_read", "旧 NFO 读不出, 相关影片这次没导入", exc, hint="重刮时会再读")
            return f"{NFO_UNREADABLE}: {failures.reason_of(exc)}"
        failures.ok("legacy_nfo_read")
        if found is None:
            rec.info("legacy nfo not found", video=video_path)
            if collector is not None:
                collector.add_attempt(
                    FetchAttempt(key=NFO_SOURCE, outcome="miss", fetched_at=read_at, reason="nfo_not_found")
                )
            return "视频旁没有找到旧 NFO"
        nfo_path = found.path
        if await is_own_output(found):
            rec.info("legacy nfo skipped: own output", path=str(nfo_path))
            if collector is not None:
                collector.add_attempt(
                    FetchAttempt(key=NFO_SOURCE, outcome="miss", fetched_at=read_at, reason="own_output")
                )
            return "视频旁的 NFO 是 Amane 自己写的, 不当旧 NFO 读取"
        nfo = parse_nfo(found.content, number, tag_rules=[self._config.nfo.tags, NfoConfig().tags])
        if nfo is None:
            rec.warning("legacy nfo unparsable", path=str(nfo_path))
            if collector is not None:
                collector.add_attempt(
                    FetchAttempt(
                        key=NFO_SOURCE,
                        outcome="error",
                        fetched_at=read_at,
                        reason="nfo_unparsable",
                        pages=[nfo_source_page(found, fetched_at=read_at)],
                    )
                )
            return f"{NFO_UNPARSABLE}: {nfo_path}"
        nfo_payload = nfo.model_dump()
        if collector is not None:
            collector.add_observation(
                SiteObservation(
                    key=NFO_SOURCE,
                    payload=nfo_payload,
                    detail_url=nfo.source_url,
                    fetched_at=read_at,
                    pages=[nfo_source_page(found, fetched_at=read_at)],
                )
            )

        online_found = bool(result.raw)
        _, outcome = await self._fallback_from_nfo(
            nfo,
            result.metadata,
            self._evidence(result),
            written=written_raw(result.raw),
            adopted=result.adopted_costars,
            other_film=self._other_film(result),
            fill_sites=result.evidence_fill_sites,
        )
        result.raw[NFO_SOURCE] = nfo_payload
        result.field_sources.update(result.metadata.field_sources)

        summary = LegacyNfoSummary(
            nfo_path=str(nfo_path),
            online_found=online_found,
            filled_from_nfo=[str(f) for f in outcome.filled],  # (fork, Q580) 只列真写进去的
        )
        rec.info(
            "legacy nfo imported",
            path=str(nfo_path),
            filled_from_nfo=[str(f) for f in outcome.filled],
            online_found=online_found,
        )
        return summary, outcome

    def _dvd_cover_memory(self) -> DvdCoverMemory:
        memory = getattr(self, "_dvd_cover_memory_cache", None)
        if memory is None:
            memory = self._dvd_cover_memory_cache = DvdCoverMemory(self._resource_store.data_dir)
        return memory

    async def _add_dvd_cover(
        self, result: AggregateResult, number: str, web_client: WebClient, locked: Collection[str]
    ) -> None:
        """(fork) DMM 没给封面 (搜不到) 时按图床规则直取 DVD 封面当候选, 见 ``media/dmm_dvd_cover``; 失败只记日志.

        依据只取没被身份排除 / 搁置 / 降级的来源 (``current_sources``); DMM 自己被排除或搁置时不探测."""
        if str(MetadataField.THUMB_URLS) in locked:
            return
        metadata = result.metadata
        try:
            barred = {
                str(item.get("site", "")).split(":", 1)[0]
                for item in (*result.excluded_sources, *result.held_sources, *result.demoted_sources)
            }
            if str(SiteName.DMM) in barred:
                return
            usable = {
                key: snap for key, snap in current_sources(result.raw).items() if key.split(":", 1)[0] not in barred
            }
            maker_urls = await self._repo.list_dmm_cover_urls_by_maker(number.split("-", 1)[0])
            cover = await plan_dvd_cover(
                number,
                usable,
                metadata.external_ids,
                metadata.thumb_urls,
                maker_urls,
                head_alive(web_client, IMAGE_FETCH_EGRESS),
                self._dvd_cover_memory(),
            )
            if cover is None:
                return
            rest = [u for u in metadata.thumb_urls if u != cover.url]
            # 版次没标的 (按普通版拼) 只作兜底, 不放最前
            metadata.thumb_urls = [cover.url, *rest] if cover.edition_known else [*rest, cover.url]
            metadata.item_sources.setdefault("thumb_urls", {})[cover.url] = PROBED_SOURCE
            notes = result.field_notes.setdefault(str(MetadataField.THUMB_URLS), [])
            notes.append(trace_note(cover))
            if cover.edition_known:  # ``field_sources`` 记的还是聚合时的站: 这里写明主选是探测来的
                notes.append(f"dmm_dvd_cover:primary:{cover.cid}")
            current().info("dmm dvd cover probed", number=number, cid=cover.cid, basis=cover.basis, url=cover.url)
        except Exception:
            current().warning("dmm dvd cover probe failed", number=number, exc_info=True)

    async def _review_covers(
        self,
        meta: Metadata,
        thumb_urls: list[str],
        gathered: AggregatedMetadata,
        bound: MediaFile | None,
        hot: HotSettings,
        web_client: WebClient,
        unverified: Collection[str] = (),
        *,
        swapped: bool = False,
    ) -> None:
        """封面核对并记待审 (见 ``cover_review``); 任何失败只记日志, 不影响刮削.

        请求量: 封面不在下载项里、或 ``image`` 类别在 ``nfo.gate_disabled_kinds`` 里关掉时整个跳过, 不下载; 主选封面已在物化时
        取过 (命中缓存), 别的站的封面每站只取第一张、最多 ``MAX_OTHER_SITES`` 张, 且不带大小判据 (只用来比对, 不进占位图待审清单)."""
        scraping = hot.scraping
        if (
            not thumb_urls
            or meta.id is None
            or DownloadableResource.thumb not in scraping.download_resources
            or UnresolvedKind.IMAGE.value in hot.nfo.gate_disabled_kinds
        ):
            return
        store = self._resource_store
        policy = size_policy_from_config(scraping)

        async def fetch(url: str) -> Path | None:
            return await store.acquire(url, web_client, kind="cover", size_policy=policy)

        async def fetch_other(url: str) -> Path | None:
            return await store.acquire(url, web_client, kind="cover")

        async def unscaled(url: str, path: Path, facts: CoverFacts) -> tuple[int, int]:
            record = await store.get_by_url(url)
            size = await asyncio.to_thread(unscaled_size, record, path) if record is not None else None
            return size or (facts.width, facts.height)

        try:
            local_cover: Path | None = None
            if bound is not None and not scraping.keep_existing_images:
                library = await self._repo.get_library(bound.library_id)
                assets = await asyncio.to_thread(find_legacy_assets, Path(bound.path), meta, library)
                local_cover = assets.fanart or assets.thumb
            with resource_context(
                subject_kind="movie",
                subject_key=meta.number,
                metadata_id=meta.id,
                task_id=get_task_id(),
                sites=ResourceSites.build(
                    gathered.item_sources,
                    gathered.item_origins,
                    gathered.extrafanart_urls,
                    extra=gathered.poster_fallback,
                ),
            ):
                check = await check_covers(
                    thumb_urls,
                    gathered.item_sources.get("thumb_urls", {}),
                    fetch,
                    fetch_other=fetch_other,
                    unscaled=unscaled,
                    local_cover=local_cover,
                    keep_existing=scraping.keep_existing_images,
                    number=meta.number,
                    edition_suffix=film_edition_suffix(meta.number, meta.raw),
                    unverified_cids=unverified,
                    swapped=swapped,
                    poster_source=await poster_crop_origin(store, meta.poster_urls),
                )
            if check.checked:
                await self._repo.replace_image_reviews(
                    meta.id, check.findings, checked=check.checked, notes=check.notes
                )
        except Exception:
            current().warning("cover check failed", number=meta.number, exc_info=True)

    @staticmethod
    def _note_fallback_posters(metadata: AggregatedMetadata, poster_urls: Sequence[str]) -> None:
        """海报真用上了降级站的地址 (裁切没成功 / 关了裁切 / 没物化成): 第二层照常要来源站, 在这里补记进 ``item_sources``."""
        for url in poster_urls:
            source = metadata.poster_fallback.get(url)
            if source is not None:
                metadata.item_sources.setdefault("poster_urls", {})[url] = source

    @staticmethod
    def _note_materialized_origins(metadata: AggregatedMetadata, origins: Mapping[str, str]) -> None:
        """物化出的本地地址 (裁切海报) 记下原始网址与它出自的站: 本地地址跟快照里的网址永远对不上, 第二层靠这张对应表认来源."""
        for local, original in origins.items():
            trailers = metadata.item_sources.get("trailer_urls", {})
            if original in trailers:  # (fork) 预告片备用来源: 其它清晰度 / 存档副本记在原址的站名下
                metadata.item_origins[local] = original
                trailers[local] = trailers[original]
                continue
            source = next(
                (
                    sources[original]
                    for sources in (
                        metadata.item_sources.get("thumb_urls", {}),
                        metadata.item_sources.get("poster_urls", {}),
                    )
                    if original in sources
                ),
                None,
            )
            metadata.item_origins[local] = original
            if source is not None:
                metadata.item_sources.setdefault("poster_urls", {})[local] = source

    async def _keep_unread_links(
        self, result: AggregateResult, prior: Any, raw: Mapping[str, Any], number: str
    ) -> None:
        """只在来源库有快照、``raw`` 里没有的站, 联网刮削读不到它 (离线刮削与重算才读), 结果里没有它的链接与站内编号:
        照库里现值保留, 不因为这次没读就删掉. 这次取到了它 (在 ``raw`` 里) 或身份判定挡下的不在其内."""
        store = sources_runtime.get_store()
        if store is None or prior is None or prior.id is None:
            return
        blocked = {
            key
            for entry in (*result.excluded_sources, *result.held_sources)
            for key in (entry.get("site"), *(entry.get("cache_keys") or ()))
        }
        blocked |= {item.get("key") for item in result.rescue_report if item.get("status") == "discarded"}
        missing = [
            (name, key, value, target)
            for name, stored, target in (
                ("source_urls", prior.source_urls, result.metadata.source_urls),
                ("external_ids", prior.external_ids, result.metadata.external_ids),
            )
            for key, value in (stored or {}).items()
            if key not in target
            and key not in raw
            and key not in (prior.raw or {})
            and not blocked & {key, key.split(":", 1)[0]}
        ]
        if not missing:
            return
        try:
            by_number = len(await self._repo.list_metadata_by_number(number)) < 2
            versions = await store.movie_snapshot_versions(prior.id, number, by_number=by_number)
        except Exception:
            current().warning("stored links unchecked, sources unreadable", number=number, exc_info=True)
            return
        for name, key, value, target in missing:
            if held_in_current(versions, name, key, value):
                target[key] = value

    @staticmethod
    def _carry_released(raw: dict[str, dict[str, Any]], prior: Any) -> dict[str, dict[str, Any]]:
        """库里记着 ``released`` 的站这次重新取到数据 (新快照整份取代旧的, 标记会丢) 且这次没有被排除 / 扣住:
        内容与放行时的比对维度仍是同一部 (或比不出且没有冲突维) 才把原来的记录带过去; 站点换成了别的片就不带, 照常重新核对."""
        old = (prior.raw or {}) if prior is not None else {}
        out = dict(raw)
        released: dict[str, dict[str, Any]] = {}
        candidates: list[tuple[str, MediaMetadata | None]] = []
        for key, snap in raw.items():
            before = old.get(key)
            dims = released_dims(before)
            if dims is not None and IDENTITY_MARK not in snap:
                try:
                    candidates.append((key.split(":", 1)[0], MediaMetadata.model_validate(snap)))
                except ValueError:
                    continue
                released[key.split(":", 1)[0]] = dims
        valid = released_status(build_views(candidates), released).valid
        for key in raw:
            carry = key.split(":", 1)[0] in valid and key in old and released_dims(old[key]) is not None
            if carry and IDENTITY_MARK not in raw[key]:
                out[key] = {**raw[key], IDENTITY_MARK: old[key][IDENTITY_MARK]}
        return out

    async def _record_year_namesakes(self, result: AggregateResult, number: str) -> None:
        """来源给的同名区分年份 (``高瀬りな2020``, 入口已去年份, 原写法在 ``field_notes["actor_years"]``) 的落点:

        - 去年份后的名字只命中一位演员: 有佐证 (这个年份写法已是他的别名, 或他在别的影片的来源快照里也写成同一个写法) 才并进他,
          带年份的原写法统一成全角括号 (``名字（2013）``, ``alias_clean`` 放行) 存成别名; 没有佐证只记日志 (只有一位演员, 待审里没有可选的);
        - 命中多位同名异人: 不并进任何一位, 记一条「演员重名」待审 (列出各同名演员, 原写法写在理由里); 聚合已把带年份的写法留在结果里;
        - 没命中: 什么都不做 (新建的演员用去年份的名字).
        失败只记日志, 不挡刮削."""
        for entry in result.field_notes.get("actor_years", []):
            original = entry.split(":", 2)[-1]
            names = scrub_actor_name(original).names
            if len(names) != 1:
                continue
            alias = year_alias(original, names[0])
            try:
                hits = await self._repo.actor_name_candidates(names[0])
                if len(hits) == 1:
                    if await self._repo.actor_year_form_evidence(hits[0][0], {original, alias}, number):
                        await self._repo.add_actor_alias_row(hits[0][0], alias)
                    else:
                        current().info("year namesake kept off", number=number, original=original, actor_id=hits[0][0])
                elif len(hits) > 1:
                    display = list(dict.fromkeys(name for _, name in hits))
                    if len(display) > 1 and await StageNameUpdater(self._repo, self._hot()).settled_names(display):
                        continue  # (fork) 库里的材料已说明不构成同一人的证据
                    if len(display) > 1:
                        await self._repo.add_pending_facet_dedup(
                            FacetGroupDraft(
                                kind=FacetKind.ACTOR,
                                names=display,
                                reason=(
                                    f"{number} 的来源写作「{original}」(同名区分年份); 去掉年份后「{names[0]}」命中 "
                                    f"{len(hits)} 位演员 (id {', '.join(str(i) for i, _ in hits)}), 没有并入任何一位"
                                ),
                                source=FacetDedupSource.RULE,
                            )
                        )
                    else:
                        current().warning(
                            "year namesake: same display name on several actors",
                            name=names[0],
                            ids=[i for i, _ in hits],
                        )
            except Exception as error:
                current().warning("year namesake record failed", name=original, error=str(error))

    async def _load_actor_identity(
        self, names: Collection[str], *, exclude_metadata_id: int | None = None, number: str | None = None
    ) -> dict[str, ActorEntity]:
        """名字 → 演员库实体 (id 与已知性别), 供聚合判断不同艺名是否同一人. 只读, 批量查询. 给了本片番号时, 同名异人按本片证据定实体
        (演员页作品列表, 见 ``conflict_rules.load_actor_identity``)."""
        return await load_actor_identity(
            self._repo, names, exclude_metadata_id=exclude_metadata_id, number=number
        )  # (fork) 与审核页重试 / 重审共用同一个加载函数

    async def _maker_lexicon(self) -> MakerLexicon | None:
        """片商 / 发行商复合写法拆分的库内佐证; 读取失败只记日志 (这时只凭同片别的来源确认)."""
        try:
            return await self._repo.maker_lexicon()
        except Exception:
            current().warning("maker lexicon unavailable, splitting by same-film evidence only", exc_info=True)
            return None

    async def _series_census(self) -> SeriesCensus:
        """系列闸的库内佐证 (同一系列值出现在几个番号上等); 读取失败只记日志, 返回标着 ``unavailable`` 的空统计: 官方没给系列时第三方的
        核对不了, 不放行, 库里已有的系列保持原样."""
        try:
            return await self._repo.series_census()
        except Exception:
            current().warning("series census unavailable, third-party series cannot be verified", exc_info=True)
            return SeriesCensus(unavailable=True)

    async def _load_rules(self, names: RuleQuery) -> RulesByKind | None:
        """按本次候选名取治理规则, 供聚合在取值前折叠分类字段.

        读取失败只保证取值期不中断: 落库期仍会按本行候选名重读一次, 那一步失败照常让任务失败.
        """
        try:
            return await self._repo.load_rules_for_names(names)
        except Exception:
            current().warning(
                "facet rules unavailable, resolving without rules", kinds=sorted(str(k) for k in names), exc_info=True
            )
            return None

    def failure_result(self, payload: ScrapePayload) -> ScrapeResult | None:
        """抓取之后崩掉时, 站点明细仍要能回答"为什么刮不到"."""
        outcomes = current().site_outcomes(include_unqueried=True)
        if not outcomes:
            return None
        return ScrapeResult(
            field_sources={},
            failed_sites=[row.site for row in outcomes if row.outcome is SiteOutcomeKind.FAILED],
            outcomes=outcomes,
        )

    async def _auto_organize_followups(self, payload: ScrapePayload, file: MediaFile | None) -> list[FollowupTask]:
        """库开启自动整理时为本次刮削的那一个文件描述 ORGANIZE 后继.

        范围只有该文件, 且后继只在父成功后创建, 因此整理必然发生在它刮削完成之后.
        按番号刮削没有可落盘的 `MediaFile` (库因此未知), 不在此列; `media_file_id` 非空但读不到
        文件或库说明索引与任务不一致, 记 debug 后不链.
        ``priority=-1``: 不抢占交互提交的任务; 自动整理彼此仍按 FIFO.

        整段 ``except`` 只为不让已写库的刮削任务转为 FAILED; 这一支不可达于任何预期输入, 出现即模型或
        数据库有问题, 按异常记日志. 此时整理不会发生, 该文件停在「已刮削未落盘」, 与完成事务失败同属不覆盖窗口.
        """
        if payload.media_file_id is None or payload.no_organize:
            return []
        if file is None or file.id is None:
            current().debug("auto organize skipped: media file missing", media_file_id=payload.media_file_id)
            return []
        try:
            library = await self._repo.get_library(file.library_id)
            if library is None:
                current().debug("auto organize skipped: library missing", library_id=file.library_id)
                return []
            if not library.auto_organize:
                return []
            # 测试模式撤回排队或运行时不再派自动整理: 否则刚挪回的文件会被整理走. 撤回做完后由用户或下次刮削再触发.
            if await self._repo.list_tasks(
                statuses=(TaskStatus.QUEUED, TaskStatus.RUNNING), task_types=(TaskType.TEST_MODE_UNDO,), limit=1
            ):
                current().info("auto organize skipped: test mode undo pending", media_file_id=file.id)
                return []
            organize = OrganizePayload(library_id=file.library_id, media_file_ids=[file.id], skip_organized=True)
            return [
                FollowupTask(
                    key=f"organize:{file.id}",
                    task_type=TaskType.ORGANIZE,
                    payload=organize.model_dump(mode="json"),
                    priority=-1,
                )
            ]
        except Exception:
            current().exception("failed to build auto organize followup", media_file_id=file.id)
            return []

    async def _record_actor_site_ids(self, raw: Mapping[str, object], metadata_id: int) -> None:
        """DMM / r18dev 快照里署名带的女优编号记到演员实体上 (``actor_site_ids``); 失败不阻断主流程."""
        try:
            entries = actor_site_id_entries(raw, await self._repo.get_film_cast_names(metadata_id))
            if entries:
                await self._repo.record_actor_site_ids(entries)
        except Exception:
            current().warning("failed to record actor site ids", exc_info=True)

    async def _actor_scrape_followups(self, actor_names: list[str], *, no_organize: bool) -> list[FollowupTask]:
        """为尚未刮削的影片演员描述 ACTOR_SCRAPE 后继; 失败不阻断主流程.

        ``meta.actors`` 已是 FacetRule 后的规范名, 与 sync_metadata_facets 创建的 Actor 对应, 缺失名静默跳过.
        跳过已有站点快照者 (快照可复用); 只有 sougouwiki 的艺名核对快照不算.
        ``priority=-1``: 批量产生的演员任务不能抢占影片任务.
        """
        if not actor_names:
            return []
        try:
            actors = await self._repo.get_actors_by_names(actor_names)
            return [
                FollowupTask(
                    key=f"actor-scrape:{actor_id}",
                    task_type=TaskType.ACTOR_SCRAPE,
                    payload=ActorScrapePayload(actor_id=actor_id, no_organize=no_organize).model_dump(mode="json"),
                    priority=ACTOR_FOLLOWUP_PRIORITY,
                )
                for actor_id in actors_needing_scrape(self._hot(), actors)
            ]
        except Exception:
            current().warning("failed to build actor scrape followups", actors=actor_names, exc_info=True)
            return []

    async def _unasked_cast_followups(
        self, payload: ScrapePayload, variant: str, meta: Metadata, *, partial: bool
    ) -> list[FollowupTask]:
        """(fork) 刮完还有待审共演、而有完整演员表来源没快照的: 排一个只问缺的站的后续任务 (点名问, 它自己不再排下一个). 失败不阻断主流程."""
        if partial or payload.offline or payload.ask_named or payload.only_sites or payload.backfill:
            return []
        if payload.translation_retry or meta.id is None or not (sites := unasked_cast_sites(meta.raw)):
            return []
        try:
            records = await self._repo.list_costar_records(meta.id)
            if not any(r.status == CostarStatus.PENDING.value for r in records):
                return []
            content_type = ContentType(meta.content_type)
            sites = await askable_sites(
                self._hot(), sources_runtime.get_store(), meta.number, content_type, meta.release, sites
            )
            crawlers = await self._factory.get_crawlers(sites)
            query = reference_query(meta)  # (fork) 带库里的演员名: 不带时按演员检索的站一律不收
            sites = [
                site
                for site in sites
                if (crawler := crawlers.get(site)) is not None
                and (not isinstance(crawler, RoutedCrawler) or crawler.accepts(query))
            ]
            if not sites:
                return []
        except Exception:
            current().warning("failed to build cast refetch followup", number=payload.number, exc_info=True)
            return []
        return [
            FollowupTask(
                key=f"costar-cast:{meta.id}",
                task_type=TaskType.SCRAPE,
                payload=ScrapePayload(
                    number=payload.number,
                    content_type=payload.content_type,
                    variant=variant,
                    media_file_id=payload.media_file_id,
                    only_sites=sites,
                    ask_named=True,
                    no_organize=True,
                ).model_dump(mode="json"),
                priority=BACKFILL_PRIORITY,
            )
        ]

    async def _film_page_followups(
        self, costars: Sequence[Mapping[str, object]], number: str | None = None
    ) -> list[FollowupTask]:
        """(fork) 凭资料页补进名单的人, 资料页还没解析过条目日期与片名的: 按缺的站重新解析 (没存原页的请求一次).
        给 ``number`` 时, 列了本片、因页面没重读过而没被采用的资料页也排一次. 失败不阻断主流程."""
        # 认不出页面条目是不是本片的也补读: 补上日期才判得了
        wanted = (PAGE_ADDED, CostarReason.PAGE_UNMATCHED, CostarReason.PAGE_UNMATCHED_LISTED)
        names = {str(entry["name"]) for entry in costars if entry.get("reason") in wanted}
        if not names and not number:
            return []
        try:
            ids = await self._repo.actor_ids_by_name(names)
            pages = await self._repo.actors_with_undated_film_pages(list(ids.values())) if names else {}
            unread = await self._repo.actors_with_unread_film_pages(number) if number else {}
            for actor_id, sites in unread.items():
                pages[actor_id] = sorted({*pages.get(actor_id, ()), *sites})
            return [
                FollowupTask(
                    key=f"actor-film-page:{actor_id}",
                    task_type=TaskType.ACTOR_SCRAPE,
                    payload=ActorScrapePayload(
                        actor_id=actor_id,
                        offline=True,
                        no_organize=True,
                        reparse_sites=sites,
                        refetch_sites=sites,
                    ).model_dump(mode="json"),
                    priority=ACTOR_FOLLOWUP_PRIORITY,
                )
                for actor_id, sites in sorted(pages.items())
            ]
        except Exception:
            current().warning("failed to build film page followups", actors=sorted(names), exc_info=True)
            return []

    async def translate_value(
        self, field: MetadataField, value: FieldValue, number: str = ""
    ) -> tuple[FieldValue, bool]:
        """把审核页选定的取值按刮削同一条路径翻译 (``_translate_metadata``: 标题 / 简介走翻译器, 标签走译名表).

        字段不在 ``llm.translate_fields`` 里, 或没有翻译器 (LLM 翻译关闭, 刮削也直接写原文) 时原样返回、不算失败;
        有翻译器却没拿到译文时第二项为 True, 调用方不应落库. 全程不抛.
        """
        hot = self._hot()
        translator = self._current_translator()
        if field is MetadataField.TAGS and isinstance(value, list):
            # 标签收敛不依赖翻译; 译名表与翻译器只在有翻译器且开了标签翻译时参与.
            scratch = AggregatedMetadata(number=number)
            scratch.tags = list(value)
            failed_tags = await self._canonicalize_tags(scratch, hot, translator, True)
            return scratch.tags, failed_tags
        if field not in hot.llm.translate_fields:
            return value, False
        if translator is None:
            return value, False  # 没开 LLM 翻译: 刮削直接写原文, 这里同样不算失败
        scratch = AggregatedMetadata(number=number)
        await self._fill_credits(scratch)
        match field, value:
            case MetadataField.TITLE, str():
                scratch.title = value
            case MetadataField.PLOT, str():
                scratch.plot = value
            case _:
                return value, False
        failed = await self._translate_metadata(
            scratch, hot.scraping.field_language, True, translator=translator, hot=hot
        )
        translated: FieldValue | None = {
            MetadataField.TITLE: scratch.title,
            MetadataField.PLOT: scratch.plot,
        }[field]
        return (translated if translated is not None else value), str(field) in failed

    async def _translate_metadata(
        self,
        metadata: AggregatedMetadata,
        field_language: FieldLanguage,
        use_cache: bool,
        *,
        translator: Translator,
        hot: HotSettings,
        existing_plot: str | None = None,
        kept_terms_out: list[str] | None = None,
        plot_has_record: bool = True,
        plot_source: str | None = None,
        prior_plots: Sequence[str] = (),
        source_plot: str | None = None,
        plot_records: Mapping[str, PriorTranslation] | None = None,
        voided_plots: Sequence[str] = (),
        retried: int = 0,
        skip: Collection[str] = (),
        signed: Sequence[str] = (),
    ) -> list[str]:
        """就地翻译 ``llm.translate_fields`` 中的文本标量. 单字段失败不影响其余, 全程不抛.
        ``use_cache`` 为 False 时跳过译文缓存读取, 但仍刷新缓存. ``retried`` 不为 0 (第几次队尾重译, fork) 时库里合格的旧简介也不沿用, 只在没译好时留着;
        重译只为简介, 标题照常用缓存.
        ``skip`` (fork) 里的字段写不进去 (锁定 / 范围外), 原样不动.
        返回翻译失败 (需要翻译却没拿到译文, 仍是原文) 的字段名. ``kept_terms_out`` 非空时收集简介里合法保留的原文词.
        """
        failed: list[str] = []
        fields = hot.llm.translate_fields
        # (fork) 标题来源是旧 NFO (网上完全没有标题时的兜底值) 也照常按普通标题翻译: 旧 NFO 不是可靠来源, 「用户自己的写法不翻译」的前提
        # (导入记录与落库值逐字比对) 已不存在 (比对只在网上完全没有这个字段时兜底).
        if MetadataField.TITLE in fields and metadata.title and str(MetadataField.TITLE) not in skip:
            translated = await self._translate_field(
                translator, metadata.title, field_language, MetadataField.TITLE, use_cache or retried > 0
            )
            if translated:
                metadata.title = translated
            elif self._translation_missed(metadata.title, field_language, MetadataField.TITLE):
                failed.append(str(MetadataField.TITLE))
        if MetadataField.PLOT in fields and metadata.plot and str(MetadataField.PLOT) not in skip:
            terms = await self._plot_terms(metadata, signed)
            kept: list[str] = []
            target = field_language.get(MetadataField.PLOT)
            reuse_stored = use_cache and retried == 0  # (fork)
            # 基线: 缓存和第二层都没有这部片简介的译文记录 (``plot_has_record`` 为假), 库里的简介已是合格的目标语言译文 ->
            # 把它当作当前原文的译文, 不调模型 (没有证据表明原文变过); 以后原文哈希对不上才重新翻译.
            # 旧 NFO 不是可靠来源: 库里简介来自旧 NFO (或来源不明) 时不立基线, 在线照常翻译, 离线算「需要模型」并保留库里原值.
            # 缓存里已有这部片旧原文的译文行 (原文换过) 同样说明库里的简介可能是旧原文的译文, 不立基线.
            baseline = (
                strip_promo_boilerplate(
                    existing_plot
                )  # (fork) 沿用的库内译文同样去掉宣传套话; 去完是空的不当译文, 照常翻译
                if existing_plot
                and reuse_stored
                and not plot_has_record
                and plot_source
                and plot_source != NFO_SOURCE
                and existing_plot
                and target is not None
                and self._usable_existing_plot(existing_plot, target, terms)
                and not is_garbled(existing_plot)
                and not is_translation_refusal(existing_plot)
                and rejection_reason(existing_plot, metadata.plot, "", target, MetadataField.PLOT) is None
                and not await self._old_plot_cached(translator, prior_plots, target, terms)
                else None
            )
            if await self._keep_existing_plot(
                translator,
                metadata,
                field_language,
                reuse_stored,
                terms,
                existing_plot=existing_plot,
                plot_source=plot_source,
                source_plot=source_plot,
                plot_records=plot_records or {},
                voided_plots=voided_plots,
            ):
                assert existing_plot is not None
                current().info(
                    "plot translation kept: stored translation, source text unchanged", number=metadata.number
                )
                # (fork) 沿用的库内译文同样去掉宣传套话 (清理规则改过后, 旧译文里可能还留着)
                metadata.plot = strip_promo_boilerplate(existing_plot) or existing_plot
                return failed
            # (fork) 库里已有的目标语言译文只是结尾带着宣传套话 (清理规则后加, 译文缓存键因原文去套话而失效): 去套话是确定性的处理, 不需要模型,
            # 去完仍是完整的目标语言简介就直接采用 (KNMB-015 / FTHTD-066); 去完是空的或不是目标语言的, 才走下面的翻译 (离线算「需要模型」).
            cleaned = strip_promo_boilerplate(existing_plot) if existing_plot else None
            if (
                cleaned
                and existing_plot
                and cleaned != existing_plot
                and reuse_stored
                and plot_source
                and plot_source != NFO_SOURCE
                and target is not None
                and not _plot_made_from_voided(existing_plot, metadata.plot, voided_plots, plot_records or {}, terms)
                and self._usable_existing_plot(cleaned, target, terms)
                and not is_garbled(cleaned)
                and not is_translation_refusal(cleaned)
                and rejection_reason(cleaned, metadata.plot, "", target, MetadataField.PLOT) is None
                # 原文只是去了套话 (旧原文去套话后就是现在的原文) 时, 缓存里有旧原文的译文行正说明库里译文就是它的译文
                and (
                    any((strip_promo_boilerplate(old) or old) == metadata.plot for old in prior_plots)
                    or not await self._old_plot_cached(translator, prior_plots, target, terms)
                )
            ):
                current().info(
                    "plot translation kept: stored translation minus promo boilerplate", number=metadata.number
                )
                metadata.plot = cleaned
                return failed
            with asking_from(retried):  # (fork) 排到队尾的重译换问法
                translated, names_altered = await self._translate_plot(
                    translator,
                    metadata,
                    field_language,
                    use_cache,
                    terms,
                    kept_out=kept,
                    baseline=baseline,
                    retried=retried,
                )
            # (fork) 该翻译却没拿到译文 (模型答的不能用、服务没给出译文) 与改了人名同样处理: 留着库里的中文, 由队尾重译 (``translation_retry``)
            # 再试. 离线闸门拦下的不算: 那是「需要模型」, 不是失败
            untranslated = target is not None and needs_llm_translation(metadata.plot.strip(), target)
            if (
                translated is None
                and (names_altered or (untranslated and not offline.blocking()))
                and existing_plot
                and plot_source
                != NFO_SOURCE  # (fork, 2026-12-19) 来自旧 NFO 的库内译文不顶替网上原文 (旧 NFO 不是可信来源)
                and target is not None
                and (
                    self._usable_existing_plot(existing_plot, target, terms)
                    # (fork) 库里的中文简介夹着几个漏译的日文词, 也比整篇日文原文好
                    or (
                        target in (Language.ZH_CN, Language.ZH_TW)
                        and mostly_chinese(existing_plot, (*terms[0], *terms[1]))
                        and not looks_repetitive(existing_plot)
                    )
                )
            ):
                # 译文改了人名、不合格且重试仍不合格, 或服务没给出译文: 库里已有目标语言的简介就留着, 不用外语原文去覆盖它 (简介要全是中文).
                # 仍记进翻译失败字段, 不静默保留 (旧简介是这次翻译之前留下的, 没通过这次的校验).
                current().warning(
                    "plot translation failed, kept existing plot", number=metadata.number, names_altered=names_altered
                )
                metadata.plot = existing_plot
                record_plot_kept()  # (fork)
                failed.append(str(MetadataField.PLOT))
                return failed
            if translated and _unmask_blocked() and has_word_mask(metadata.plot) and has_word_mask(translated):
                # 原文里还有没还原的打码字, 缓存里的译文是按带打码的原文译的, 打码原样带进了译文: 不采用. 离线只记「需要模型」, 保留原文,
                # 等打码还原之后再译 (译文里没有打码字的照常采用). (fork) 只在这次打码还原本身因离线被拦下时: 还原没被拦 (沿用了留存的答复,
                # 或那几处本来就不问模型) 时调模型也只会得到同样带打码的原文, 在线照样采用这份译文, 离线也采用, 两边一致.
                with contextlib.suppress(offline.ModelCallSkipped):
                    offline.check(f"translate:{MetadataField.PLOT}")
                if self._translation_missed(metadata.plot, field_language, MetadataField.PLOT):
                    failed.append(str(MetadataField.PLOT))
                return failed
            # 译文里可能带出机翻的宣传套话 (缓存里的旧译文也一样), 落库前再清一遍; 清空则保留原文.
            translated = strip_promo_boilerplate(translated)
            if translated and target is not None:
                # (fork) 按作废还原文本译的旧简介不参加比较: 选回它还会记成现在这份文本的译文, 以后再也认不出
                stale = _plot_made_from_voided(existing_plot, metadata.plot, voided_plots, plot_records or {}, terms)
                translated = await self._weigh_translation(
                    translator,
                    metadata.plot,
                    translated,
                    None if stale else existing_plot,
                    field_language,
                    terms,
                    retried=retried,
                )
            if translated:
                metadata.plot = translated
                # 留痕记在落库值上: 套话清理之后仍在简介里的词才算.
                if kept_terms_out is not None:
                    kept_terms_out.extend(t for t in kept if t in translated)
            elif self._translation_missed(metadata.plot, field_language, MetadataField.PLOT):
                failed.append(str(MetadataField.PLOT))
        return failed

    async def _canonicalize_tags(
        self,
        metadata: AggregatedMetadata,
        hot: HotSettings,
        translator: Translator | None,
        use_cache: bool,
        raw: Mapping[str, Mapping[str, Any]] | None = None,
        tag_chain: Sequence[str] = (),
    ) -> bool:
        """标签收敛 (见 ``handlers/genre_canon.py``): 生成型丢弃与类别映射不依赖翻译, 剩余标签仅在有翻译器且
        ``llm.translate_fields`` 含标签时按译名表翻译. 返回是否有标签翻译失败. 异常忽略, 保留原标签.

        (fork) 选中的站收敛后一个不剩时, 按 ``tag_chain`` (标签字段链) 换下一个站的标签再收敛, 来源记成换到的快照键
        (``aggregate/tag_fallback.py``)."""
        target = hot.scraping.field_language.get(MetadataField.TAGS) or DEFAULT_TAG_TARGET
        # JavLibrary 作品页的类别代码 (只在 raw 快照里): 类别表没有的隐藏类别据此认出.
        genre_codes = parse_genre_codes(((raw or {}).get(SiteName.JAVLIBRARY.value) or {}).get("genre_codes"))
        try:
            sb = current_sandbox()
            if sb is not None:
                sb.block("genre_canon_record")  # 学到的类别映射 / 待审标签 / 译名只在内存里用, 不写库
            # 离线采用 (有闸门、没有沙盒) 也不登记未知类别 / 不落译名: 先要确定不需要模型才会写库, 采用后下一次在线刮削照常登记.
            writes = sb is None and offline.current_gate() is None
            service = GenreCanonService(
                self._repo,
                target,
                [hot.nfo.tags, NfoConfig().tags],
                translator=translator if MetadataField.TAGS in hot.llm.translate_fields else None,
                use_cache=use_cache,
                record_unknown=writes,
                persist_translations=writes,
            )
            makers = [metadata.studio, metadata.publisher]
            outcome = await service.canonicalize(metadata.tags, metadata.number, genre_codes, makers=makers)
            if not outcome.tags and raw:  # (fork) 选中的站只给了属性词: 按字段链换站
                tags_key = str(MetadataField.TAGS)
                for key, tags in fallback_tag_sources(raw, tag_chain, metadata.field_sources.get(tags_key)):
                    alt = await service.canonicalize(tags, metadata.number, genre_codes, makers=makers)
                    if alt.tags:
                        outcome = alt
                        metadata.field_sources[tags_key] = key
                        break
        except Exception as e:
            current().warning("tag canonicalization failed, keeping original", error=str(e))
            return True
        metadata.tags = outcome.tags
        return outcome.failed

    @staticmethod
    def _usable_existing_plot(
        existing: str, target: Language, terms: tuple[Sequence[str], Sequence[str], Sequence[str]]
    ) -> bool:
        """库里的旧简介能不能当「已有的目标语言简介」保留: 先把这部片的人名 (必需与别名) 去掉再判语言, 否则
        「木下ひまり饰演…」这种好译文会因为夹着假名人名被判成需要翻译; 循环重复的坏译文不算."""
        text = existing.strip()
        for name in sorted({*terms[0], *terms[1]}, key=len, reverse=True):
            text = compiled_term(name).sub("", text)
        return bool(text.strip()) and not needs_llm_translation(text.strip(), target) and not looks_repetitive(existing)

    async def _keep_existing_plot(
        self,
        translator: Translator,
        metadata: AggregatedMetadata,
        field_language: FieldLanguage,
        use_cache: bool,
        terms: tuple[Sequence[str], Sequence[str], Sequence[str]],
        *,
        existing_plot: str | None,
        plot_source: str | None,
        source_plot: str | None,
        plot_records: Mapping[str, PriorTranslation],
        voided_plots: Sequence[str] = (),
    ) -> bool:
        """原文没变时, 译文缓存 / 第二层里的译文等级不高于库里已有译文的, 不覆盖它 (离线重算与在线都一样).

        条件 (全满足才保留): 库里的简介不是旧 NFO 来的, 是合格的目标语言译文, 本片必需名字都原样在; 原文没变 —— 现在要翻译的原文与库里简介的
        来源站快照里的原文一致 (``source_plot``; 别的站、旧 NFO 的原文不算), 或第二层有这份原文 (送翻译写法的哈希) 的译文记录 (``plot_records``);
        翻译这份原文会沿用的已有译文等级 (``known_translation_rank``) 低于库里译文的等级 (``_existing_plot_rank``: 只认输出就是库里简介、或输入就是
        当前原文的那条记录), 同级时只有缓存里的不覆盖 (第二层记录照旧采用).

        (fork) 打码还原改正后, 送翻译的文本也算原文: 能证明库里译文是按作废的还原文本 (``voided_plots``) 译的就不保留
        (``lineage/translation_link.made_from_voided_text``).

        所以库里保留下来的若是错译文, 只有不用译文缓存重刮 (``use_cache`` 为假) 才会换掉.
        """
        target = field_language.get(MetadataField.PLOT)
        plot = (metadata.plot or "").strip()
        if (
            not use_cache
            or target is None
            or not existing_plot
            or not plot_source
            or plot_source == NFO_SOURCE
            or not isinstance(translator, LLMTranslator)
            or looks_repetitive(existing_plot)
            or is_garbled(existing_plot)
            or is_translation_refusal(existing_plot)
            or rejection_reason(existing_plot, plot, "", target, MetadataField.PLOT) is not None
            # 库里的译文必须是译好的: 去掉本片人名后残留的假名段都得是原文里原样的专有名词 (「『さり』」「九十九メイ」这类), 不能是漏译.
            or judge_residue(existing_plot, plot, _residue_names(terms)).failed
        ):
            return False
        required, aliases, glossary = terms
        guarded = protect(plot, required, aliases)
        if guarded.missing(existing_plot):
            return False
        input_hash = hashlib.sha256(guarded.text.strip().encode("utf-8")).hexdigest()
        unchanged = source_plot is not None and plot == source_plot.strip()
        key: str | None = input_hash if input_hash in plot_records else None
        if key is None and plot_records:  # (fork, A-04) 记录可能是术语表加名字之前的写法; 用得着时才逐个组合
            hashes = (
                hashlib.sha256(g.text.strip().encode("utf-8")).hexdigest()
                for g in fewer_term_guards(plot, required, aliases)
            )
            key = next((h for h in hashes if h in plot_records), None)
        if not unchanged and key is None:
            return False  # 原文变了 (或说不清没变): 不保留库里的译文
        if _plot_made_from_voided(existing_plot, plot, voided_plots, plot_records, terms):
            return False
        # (fork, Q528) 同一原文的译文记录里有尖括号词、库里这份缺了 (以前当网页标签删掉了): 不保留, 按记录 / 缓存重新取
        if (
            key is not None
            and (record := plot_records.get(key)) is not None
            and any(word not in existing_plot for word in _ANGLE_WORD.findall(normalize_long_text(record.output) or ""))
        ):
            return False
        known = await translator.known_translation_rank(guarded.text, target, MetadataField.PLOT, glossary=glossary)
        if known is None:
            # (fork, A-04) 术语表多了名字, 送翻译的写法就变了, 按现在的写法查不到: 第二层记着、或译文缓存里有这份原文按旧写法
            # (少换几个名字) 译过的, 库里译文又过得了译后检查, 保留, 不重译. 缓存行不分是哪部片的, 只在原文没变时认
            translated_before = key is not None or (
                unchanged
                and await translator.has_cached_rows(
                    [g.text.strip() for g in fewer_term_guards(plot, required, aliases)], target, MetadataField.PLOT
                )
            )
            return translated_before and not check_translation(existing_plot, plot, target, required, stored=True)
        existing_rank = _existing_plot_rank(plot_records, existing_plot, input_hash, guarded.restore)
        # 同级时缓存里的不覆盖库里的; 第二层记着同一份原文译过 (系统自己的记录) 同级时照旧采用它.
        # (fork) 同级的缓存译文比库里译文的记录新 (这份原文在库里译文之后又译过, 如调模型的离线重算写回的那份) 也照旧采用:
        # 重算因缓存里没有译文而重译, 采用时缓存里有了这份, 两次的结论一样.
        newer = _later(
            known.translated_at, _existing_plot_translated_at(plot_records, existing_plot, input_hash, guarded.restore)
        )
        return known.rank < existing_rank or (known.rank == existing_rank and not known.from_record and not newer)

    async def _voided_plots(self, prior: Metadata | None) -> list[str]:
        """(fork) 这部片简介可能已经作废的还原结果: 被取代的, 加上现行记录的 (翻译在写还原记录之前, 规则刚改过时旧结果还是现行的;
        与现在要译的文本相同的由 ``made_from_voided_text`` 跳过)."""
        if prior is None or prior.id is None:
            return []
        old = (await self._repo.list_voided_unmask(MetadataField.PLOT, prior.id)).get(prior.id, [])
        records = await self._repo.list_unmask_records(prior.id)
        return [*old, *(r.restored for r in records if r.field == MetadataField.PLOT)]

    @staticmethod
    async def _record_materialized(meta: Metadata, inputs: str, covers: str | None, hd: str | None) -> None:
        """(fork) 第二层: 联网物化的输入与写进库的图片 (``lineage/image_drift.py``). 写失败只记 warning, 不挡刮削 (之后重算按图片现值判)."""
        store = lineage_runtime.get_store()
        if store is None:
            return
        try:
            await record_materialized(store, meta, inputs, task_id=get_task_id(), covers=covers, hd=hd)
        except Exception:
            current().warning("image materialization record failed", number=meta.number, exc_info=True)

    async def restorable_images(
        self, prior: Metadata, raw: Mapping[str, Any], candidate: AggregatedMetadata
    ) -> dict[str, list[str]]:
        """(fork, Q573) 现用网址是占位图、能换回记过的那张的图片字段 (``scrape_keep.restored_images``); 出错当没有.

        (fork, Q625) 封套空着而缓存里 DMM 剧照首张就是本片封套的 (``cover_orient.sample_jacket``) 也算: 重算据此排重做图片."""
        jacket: dict[str, list[str]] = {}
        try:
            if (
                not prior.thumb_urls
                and str(MetadataField.THUMB_URLS) not in (prior.locked_fields or [])
                and DownloadableResource.thumb in self._hot().scraping.download_resources
                and (
                    picked := await sample_jacket(
                        self._resource_store,
                        first_samples(candidate.extrafanart_urls or prior.extrafanart_urls),
                        [*(prior.poster_urls or []), *candidate.thumb_urls],
                        front_ratio=self._hot().scraping.poster_ratio,
                    )
                )
            ):
                jacket[str(MetadataField.THUMB_URLS)] = [picked[0]]
            found = await restored_images(
                self._resource_store,
                lineage_runtime.get_store(),
                prior,
                raw,
                {MetadataField.THUMB_URLS: candidate.thumb_urls, MetadataField.POSTER_URLS: candidate.poster_urls},
                self._hot().scraping.download_resources,
            )
        except Exception:
            current().warning("placeholder cover lookup failed", number=prior.number, exc_info=True)
            return jacket
        return jacket | {
            str(field): urls for field, urls in found.items() if str(field) not in (prior.locked_fields or [])
        }

    async def settled_covers(self, prior: Metadata, candidate: AggregatedMetadata) -> set[str]:
        """(fork) 缓存里就能断定不会换掉现用封面的候选 (``cover_orient.settled_hd_covers``); 出错当没有."""
        try:
            return await settled_hd_covers(
                self._resource_store,
                _current_cover(prior),
                candidate.thumb_urls or [],
                front_ratio=self._hot().scraping.poster_ratio,
                tolerance=self._hot().scraping.cover_ratio_tolerance,
            )
        except Exception:
            current().warning("cached cover check failed", number=prior.number, exc_info=True)
            return set()

    @staticmethod
    async def _last_materialized(prior: Metadata) -> Materialized | None:
        """(fork) 这部片最近一次联网物化的记录; 没启用 / 没记录 / 出错都当没有."""
        try:
            return await last_materialized(lineage_runtime.get_store(), prior.number, prior.variant or "")
        except Exception:
            current().warning("image materialization lookup failed", number=prior.number, exc_info=True)
            return None

    @staticmethod
    async def _translation_history(prior: Metadata | None) -> set[str]:
        """这部片第二层里有过译文记录的字段 (含已被取代的历史记录). 没启用 / 没记录 / 出错都当没有."""
        store = lineage_runtime.get_store()
        if store is None or prior is None or prior.id is None:
            return set()
        try:
            rows = await store.rows(
                TRANSLATIONS, {"number": prior.number, "variant": prior.variant or ""}, current=False
            )
        except Exception:
            current().warning("translation history lookup failed", exc_info=True)
            return set()
        return {str(row["field"]) for row in rows}

    @staticmethod
    async def _old_plot_cached(
        translator: Translator,
        prior_plots: Sequence[str],
        target: Language,
        terms: tuple[Sequence[str], Sequence[str], Sequence[str]],
    ) -> bool:
        """译文缓存里是否有这部片库里快照里旧原文 (``prior_plots``) 的译文行: 有就说明这部片译过, 库里的简介不能当当前原文的译文."""
        if not prior_plots or not isinstance(translator, LLMTranslator):
            return False
        texts: list[str] = []
        for old in prior_plots:
            guarded = protect(old, terms[0], terms[1])
            texts.extend((old, guarded.text))
            texts.extend(g.text.strip() for g in fewer_term_guards(old, terms[0], terms[1]))  # (fork, A-04)
        return await translator.has_cached_rows(texts, target, MetadataField.PLOT)

    @staticmethod
    async def _prior_translations(prior: Metadata | None) -> dict[tuple[str, str], PriorTranslation]:
        """这部片第二层里现行的译文记录 (译文缓存没有对应行时, 按原文哈希判断原文有没有变). 第二层没启用 / 没记录 / 出错都当没有."""
        store = lineage_runtime.get_store()
        if store is None or prior is None or prior.id is None:
            return {}
        try:
            rows = await store.current_translations(prior.number, prior.variant or "")
        except Exception:
            current().warning("prior translation lookup failed", exc_info=True)
            return {}
        return {
            (str(r["field"]), str(r["input_sha256"])): PriorTranslation(
                str(r["output"]),
                str(r["model"] or ""),
                r["translated_at"],
                str(r["model_basis"] or ""),
                r["fallback_from"],  # (fork)
            )
            for r in rows
        }

    async def _existing_plot(self, number: str, variant: str, barred: Collection[str] = ()) -> str | None:
        """库里这部片现有的简介 (出错当没有).

        旧简介要看它的来源: 来源站在这次判定里被排除 / 定不下 / 存疑 (``barred``), 或库里该站的快照已带这类标记时, 旧简介
        可能就是另一部片的, 不能当「已有的目标语言简介」保留. 手改的简介不受影响; (fork, 2026-12-19) 来源是旧 NFO 的简介不是可信来源, 不当已有简介保留
        (译文被改了人名时保留网上原文并进翻译待重试, 不用旧 NFO 译文顶替).
        """
        try:
            existing = await self._repo.get_metadata_by_number(number, variant)
        except Exception as e:
            current().warning("existing plot lookup failed", error=str(e))
            return None
        if existing is None or not existing.plot:
            return None
        source = (existing.field_sources or {}).get(str(MetadataField.PLOT))
        if source == NFO_SOURCE:
            return None
        if source:
            site = source.split(":", 1)[0]
            snapshot = (existing.raw or {}).get(source) or (existing.raw or {}).get(site)
            if site in barred or source in barred or site_state(snapshot) in BARRED_STATES:
                current().warning("existing plot not kept: its source site is barred", number=number, site=source)
                return None
        return existing.plot

    async def _fill_credits(self, metadata: AggregatedMetadata) -> None:
        """审核页翻译单个取值时, 草稿里没有演员 / 片商: 按番号取出库里这部片的 (没有该片时保持为空)."""
        if not metadata.number:
            return
        try:
            rows = await self._repo.list_metadata_by_number(metadata.number)
        except Exception as e:
            current().warning("credits lookup for translation failed", error=str(e))
            return
        if not rows:
            return
        row = rows[0]  # 主条目在前
        # 同号副条目的演员也算 (简介可能提到他们)
        names = [*dict.fromkeys(n for r in rows for n in r.actors)]
        metadata.actors = [FilmActor(name=n) for n in names]
        metadata.directors = list(row.directors)
        metadata.studio, metadata.publisher, metadata.series = row.studio, row.publisher, row.series

    async def _plot_terms(
        self, metadata: AggregatedMetadata, signed: Sequence[str] = ()
    ) -> tuple[list[str], list[str], list[str]]:
        """影片简介的术语表 ``(必需, 可省略, 片商系列参考表)``, 口径见 ``translate_terms.film_terms``.
        别名取这部片演员在库里的别名; 查库失败时只用片内取值."""
        aliases: list[str] = []
        renamed: list[str] = []
        try:
            names = [split_parenthetical(a.name)[0] for a in metadata.actors]
            actors = await self._repo.get_actors_by_names(names)
            skip = {a.name for a in actors} | {
                split_parenthetical(a.name)[0] for a in metadata.actors if a.gender == ActorGender.MALE
            }
            for name in dict.fromkeys(n for n in names if n and n not in skip):
                # (fork) 站点署名是旧艺名: 按别名找到唯一一位时用她的. 共用艺名看简介写的是哪一位, 认不出就不用; 男演员只会撞上女演员的别名, 不查
                found = await self._repo.lookup_actors_by_name(name)
                if len(found) > 1:
                    known = await self._repo.get_actor_aliases_map([a.id for a in found if a.id is not None])
                    who = named_in_text([[a.name, *known.get(a.id or 0, [])] for a in found], metadata.plot or "")
                    found = [] if who is None else [found[who]]
                if len(found) == 1:
                    actors.append(found[0])
                    aliases.append(found[0].name)
                    renamed.append(found[0].name)
            ids = [a.id for a in actors if a.id is not None]
            if ids:
                for others in (await self._repo.get_actor_aliases_map(ids)).values():
                    aliases += others
        except Exception as e:
            current().warning("actor aliases lookup for plot translation failed", error=str(e))
        return film_terms(
            [a.name for a in metadata.actors],
            metadata.directors,
            aliases,
            [v for v in (metadata.studio, metadata.publisher, metadata.series) if v],
            metadata.plot or "",
            renamed,
            signed,  # (fork) 简介来源页的出演署名
        )

    @staticmethod
    def _retry_worse(
        plot: str, first: str, retry: str, terms: tuple[Sequence[str], Sequence[str], Sequence[str]]
    ) -> bool:
        """有残留假名而跳过缓存重译后, 重译是否比首译更差: 漏译残留段的假名总数更多 (按长度, 不按段数: 一段长句漏译
        比两个短词更差). 只看能客观判定的指标, 不因两次译法不同就回退: 重译把词译成了中文就是译好了."""
        names = _residue_names(terms)
        before, after = judge_residue(first, plot, names), judge_residue(retry, plot, names)
        was, now = sum(map(len, before.failed)), sum(map(len, after.failed))
        # (fork) 首译只有不足 4 个字的短残段: 多半是专名, 重译没有更少就留首译, 免得每次重刮都换一份译文
        stray_was, stray_now = stray_kana(first, plot, names), stray_kana(retry, plot, names)
        if was == now == 0 and stray_was:
            return stray_now >= stray_was
        return now > was

    @staticmethod
    async def _recache_first(
        translator: Translator, text: str, translation: str, field_language: FieldLanguage, glossary: Sequence[str]
    ) -> None:
        """回退用首译时把首译写回缓存: 重译 (跳过缓存读取) 已回写了它那份, 不盖掉的话下次刮削会命中更差的重译."""
        target = field_language.get(MetadataField.PLOT)
        if target is None or not isinstance(translator, TranslationCacheWriter):
            return
        try:
            await translator.remember(text, target, MetadataField.PLOT, translation, glossary=glossary)
        except Exception as e:
            current().warning("restoring first plot translation to cache failed", error=str(e))

    @staticmethod
    def _settle_residue(
        text: str,
        plot: str,
        terms: tuple[Sequence[str], Sequence[str], Sequence[str]],
        *,
        number: str,
        also_in: Sequence[str],
        kept_out: list[str] | None,
    ) -> None:
        """定稿译文里残留的假名: 漏译的记 warning; 专有名词只有「两次译文都保留原样」才收进 ``kept_out``
        (``also_in`` 是两次译文, 词要在每一份里都原样出现; 没有第二次译文时为空, 此时不算保留)."""
        judgement = judge_residue(text, plot, _residue_names(terms))
        if judgement.failed:
            record_plot_residue()  # (fork)
            current().warning("plot translation still has Japanese", number=number, residue=list(judgement.failed[:3]))
        if kept_out is not None and also_in:
            kept_out.extend(t for t in judgement.kept if all(t in text_ for text_ in also_in))

    async def _translate_plot(
        self,
        translator: Translator,
        metadata: AggregatedMetadata,
        field_language: FieldLanguage,
        use_cache: bool,
        terms: tuple[Sequence[str], Sequence[str], Sequence[str]],
        *,
        kept_out: list[str] | None = None,
        baseline: str | None = None,
        retried: int = 0,
    ) -> tuple[str | None, bool]:
        """翻译影片简介并保护人名: 演员名等换成占位符送翻译, 译后还原并核对 (见 ``llm/term_guard.py``);
        片商 / 系列名只进提示词参考表. 占位符丢失或必需名字没有原样出现在译文里时跳过缓存重试一次, 仍不合格记
        ``names_altered``. 返回 ``(译文, 是否因改名失败)``, 译文为 ``None`` 时调用方保留原文.

        译文里残留假名时跳过缓存重译一次, 再按 ``llm/term_keep.py`` 的口径判定: 合法保留的专有名词收进 ``kept_out``
        (两次译文都保留原样的专有名词才算), 整句漏译只记 warning. 译文本身照常返回.
        """
        plot = metadata.plot or ""
        required, aliases, glossary = terms
        guarded = protect(plot, required, aliases)
        target = field_language.get(MetadataField.PLOT)
        if target is None:
            return await self._translate_field(translator, plot, field_language, MetadataField.PLOT, use_cache), False
        if guarded.terms and needs_llm_translation(plot, target) and not needs_llm_translation(guarded.text, target):
            # 假名只出现在名字里: 换成占位符后会被当成中文跳过翻译. 此时送原文, 只靠译后核对把关.
            guarded = protect(plot, required, aliases, substitute=False)
        if (
            baseline is not None
            and not guarded.missing(baseline)
            and isinstance(translator, LLMTranslator)
            and not await translator.has_known_translation(guarded.text, target, MetadataField.PLOT, glossary=glossary)
        ):
            # 基线 (见 ``_translate_metadata``): 在线时写缓存行与第二层记录, 离线 / 沙盒只读; 都不调模型.
            # 基线必须像正常译文一样守住人名 (外层条件已核对必需名字都在); 按送翻译的写法 (人名换回占位符) 记第二层, 只对本片有效, 不写跨片共用的缓存.
            await translator.remember_baseline(
                guarded.text,
                target,
                MetadataField.PLOT,
                guarded.placeholderize(baseline),
                stored=baseline,
                glossary=glossary,
            )
            current().info("plot translation baseline: kept the stored translation", number=metadata.number)
            return baseline, False
        if not guarded.terms and not guarded.checks:
            raw = await self._translate_field(
                translator, plot, field_language, MetadataField.PLOT, use_cache, glossary=glossary
            )
            both: tuple[str, ...] = ()
            if raw is not None and _worth_reasking(raw, plot, terms) and not offline.blocking():
                # 有一段没译 (START-253「【成人式マジックはあります】」): 跳过缓存重译一次, 再按口径判定.
                # (fork) 离线闸门不放行时不重译: 重译要调模型, 拿到的就是上次 (重算调模型那次) 定下写回缓存的那份, 采用与重算得一样
                current().info("plot translation left Japanese, retrying", number=metadata.number)
                retry = await self._translate_field(
                    translator, plot, field_language, MetadataField.PLOT, False, glossary=glossary
                )
                if retry:
                    both = (raw, retry)
                    if self._retry_worse(plot, raw, retry, terms):
                        await self._recache_first(translator, plot, raw, field_language, glossary)
                    else:
                        raw = retry
            if raw is not None and lost_glossary(raw, glossary) and not offline.blocking():
                # (fork) 简介原文里的片名式系列名 / 片商名被意译了 (「素人ホイホイえろきゅん」→「素人诱惑美少年」): 跳过缓存重译一次, 取丢得少的
                current().info("plot translation altered glossary names, retrying", number=metadata.number)
                retry = await self._translate_field(
                    translator, plot, field_language, MetadataField.PLOT, False, glossary=glossary
                )
                if retry and len(lost_glossary(retry, glossary)) < len(lost_glossary(raw, glossary)):
                    raw = retry
                else:
                    await self._recache_first(translator, plot, raw, field_language, glossary)
            if raw is not None and (lost := lost_glossary(raw, glossary)):
                current().info("plot translation altered glossary names", number=metadata.number, names=lost)
            if raw is not None:
                self._settle_residue(raw, plot, terms, number=metadata.number, also_in=both, kept_out=kept_out)
            return raw, False
        fallback: str | None = None  # 首译 (已还原人名), 重译不可用时回退到它
        fallback_raw = ""  # 首译的模型原样输出 (含占位符), 回退时写回缓存
        roles = assign_roles(guarded.terms, (*required, *aliases), metadata.directors)
        for attempt in (1, 2):
            with playing(roles, 2 * retried + attempt - 1):  # (fork) 人名换成替身再送模型, 见 ``llm/stand_in.py``
                raw = await self._translate_field(
                    translator,
                    guarded.text,
                    field_language,
                    MetadataField.PLOT,
                    use_cache and attempt == 1,
                    glossary=glossary,
                )
            if raw is None:
                if fallback is None:
                    return None, False
                # 重译请求失败: 不丢掉好的首译 (只残留一段日文). 没有第二份译文, 不算保留.
                self._settle_residue(fallback, plot, terms, number=metadata.number, also_in=(), kept_out=kept_out)
                mark_stored(MetadataField.PLOT, fallback_raw, fallback)
                return fallback, False
            restored = guarded.restore(raw)
            if restored is not None and not guarded.missing(restored):
                if (
                    attempt == 1
                    and not (echoes_source(restored, plot) and is_chinese_with_kana(plot))  # (fork)
                    and _worth_reasking(restored, plot, terms)
                    and not offline.blocking()
                ):
                    # 有一段没译: 跳过缓存重译一次; 重译若改坏了人名, 仍用这一次的. (fork) 离线闸门不放行时不重译, 同上.
                    current().info("plot translation left Japanese, retrying", number=metadata.number)
                    fallback, fallback_raw = restored, raw
                    continue
                if attempt == 1 and lost_glossary(restored, glossary) and not offline.blocking():
                    # (fork) 片名式的系列名 / 片商名被意译了: 同样跳过缓存重译一次
                    current().info("plot translation altered glossary names, retrying", number=metadata.number)
                    fallback, fallback_raw = restored, raw
                    continue
                if fallback is not None and len(lost_glossary(fallback, glossary)) < len(
                    lost_glossary(restored, glossary)
                ):
                    # (fork) 重译丢的专名比首译还多: 用首译
                    await self._recache_first(translator, guarded.text, fallback_raw, field_language, glossary)
                    restored, raw = fallback, fallback_raw
                if lost := lost_glossary(restored, glossary):
                    current().info("plot translation altered glossary names", number=metadata.number, names=lost)
                both = ()
                if fallback is not None:
                    both = (fallback, restored)
                    if len(lost_glossary(restored, glossary)) >= len(
                        lost_glossary(fallback, glossary)
                    ) and self._retry_worse(plot, fallback, restored, terms):
                        await self._recache_first(translator, guarded.text, fallback_raw, field_language, glossary)
                        restored = fallback
                        raw = fallback_raw
                self._settle_residue(restored, plot, terms, number=metadata.number, also_in=both, kept_out=kept_out)
                if unromanized := unromanized_glossary(restored, glossary):
                    current().warning(
                        "plot translation may have transliterated studio / series names",
                        number=metadata.number,
                        names=unromanized,
                    )
                mark_stored(MetadataField.PLOT, raw, restored)  # 译文记录按落库值 (人名已还原) 对得上
                return restored, False
            current().info("plot translation altered names", number=metadata.number, attempt=attempt)
        if fallback is not None:
            # 重译改坏了人名: 用首译, 并把首译写回缓存 (盖掉重译回写的那份). 没有合格的第二份译文, 不算保留.
            await self._recache_first(translator, guarded.text, fallback_raw, field_language, glossary)
            self._settle_residue(fallback, plot, terms, number=metadata.number, also_in=(), kept_out=kept_out)
            mark_stored(MetadataField.PLOT, fallback_raw, fallback)
            return fallback, False
        # (fork) 主用两次都没保住人名: 备用型号再译一次
        if isinstance(translator, LLMTranslator) and translator.can_ask_backup(guarded.text) and not offline.blocking():
            current().info("plot translation altered names, asking backup model", number=metadata.number)
            with asking_backup(), playing(roles, 2 * retried):
                raw = await self._translate_field(
                    translator, guarded.text, field_language, MetadataField.PLOT, False, glossary=glossary
                )
            restored = guarded.restore(raw) if raw is not None else None
            if raw is not None and restored is not None and not guarded.missing(restored):
                self._settle_residue(restored, plot, terms, number=metadata.number, also_in=(), kept_out=kept_out)
                mark_stored(MetadataField.PLOT, raw, restored)
                return restored, False
        record_failure(MetadataField.PLOT, TranslationFailureKind.NAMES_ALTERED)
        return None, True

    async def _weigh_translation(
        self,
        translator: Translator,
        plot: str,
        translated: str,
        existing: str | None,
        field_language: FieldLanguage,
        terms: tuple[Sequence[str], Sequence[str], Sequence[str]],
        *,
        retried: int,
    ) -> str:
        """(fork) 译后检查: 有毛病的先用着、记下来排队再试; 重试的结果不比库里的好就留库里的 (取毛病最少的一次)."""
        target = field_language.get(MetadataField.PLOT)
        if target is None or translated == plot:
            return translated
        issues = check_translation(translated, plot, target, terms[0])
        if retried and existing and existing != translated:
            old = check_translation(existing, plot, target, terms[0], stored=True)
            if severity(old) <= severity(issues) and not needs_llm_translation(existing, target):
                guarded = protect(plot, terms[0], terms[1])
                await self._recache_first(
                    translator, guarded.text, guarded.placeholderize(existing), field_language, terms[2]
                )
                translated, issues = existing, old
        if issues:
            record_plot_flawed()
            current().warning("plot translation has problems", codes=sorted({i.code for i in issues}), retried=retried)
        return translated

    @staticmethod
    def _translation_missed(value: str, field_language: FieldLanguage, field: MetadataField) -> bool:
        """译文为空且原文确实需要经 LLM 翻译 (非目标语言): 记 warning 并返回 True, 供结果标记以便重刮."""
        target = field_language.get(field)
        if target is None or not needs_llm_translation(value.strip(), target):
            return False
        gate = offline.current_gate()
        if gate is not None and not gate.allow_calls and f"translate:{field}" in gate.needs_model:
            # 离线重算的模型闸门拦下了这次翻译: 这是「需要模型」, 不是翻译故障 (每百部能刷出几十条 warning), 只记 info
            current().info("plot translation needs model, kept original", field=str(field), needs_model=True)
        else:
            current().warning("plot translation failed, kept original", field=str(field))
        return True

    async def _translate_field(
        self,
        translator: Translator,
        value: str,
        field_language: FieldLanguage,
        field: MetadataField,
        use_cache: bool,
        *,
        glossary: Sequence[str] = (),
    ) -> str | None:
        """翻译单字段; 异常忽略. 无目标语言或失败时返回 None."""
        target = field_language.get(field)
        if target is None:
            return None
        try:
            result = await translator.translate(value, target, field, use_cache=use_cache, glossary=glossary)
        except Exception as e:
            current().warning("translation failed, keeping original", field=str(field), error=str(e))
            return None
        if result:
            current().debug("field translated", field=str(field), target=str(target))
        return result


_CHECKED_FAILURES = frozenset({FailureReason.NOT_FOUND})
"""「没有这部片」的失败原因: 站点确实回答了, 算核对过 (其余失败含 no_usable_metadata, 可能是解析问题, 没核对成)."""


async def pick_bound_file(repo: Repository, files: Iterable[MediaFile]) -> MediaFile | None:
    """条目已绑定的文件里第一个 (按 id) 能读到副本时长的; 都读不到时长取第一个文件; 没有文件为 None.

    按条目重刮选文件的规则 (``ScrapeHandler._bound_file`` 与批量刮削接口共用).
    """
    ordered = sorted((f for f in files if f.id is not None), key=lambda f: f.id or 0)
    for item in ordered:
        assert item.id is not None
        if await repo.copy_duration(item.id):
            return item
    return ordered[0] if ordered else None


def _plot_records(prior_records: Mapping[tuple[str, str], PriorTranslation]) -> dict[str, PriorTranslation]:
    """第二层里这部片简介的现行译文记录: 送翻译写法的哈希 -> 记录."""
    return {sha: rec for (name, sha), rec in prior_records.items() if name == str(MetadataField.PLOT)}


def _plot_made_from_voided(
    existing_plot: str | None,
    plot: str | None,
    voided: Sequence[str],
    plot_records: Mapping[str, PriorTranslation],
    terms: tuple[Sequence[str], Sequence[str], Sequence[str]],
) -> bool:
    if not existing_plot or not plot or not voided:
        return False
    outputs = {sha: rec.output for sha, rec in plot_records.items()}
    return made_from_voided_text(existing_plot, plot, voided, outputs, terms[0], terms[1])


def _existing_plot_records(
    plot_records: Mapping[str, PriorTranslation],
    existing_plot: str,
    input_hash: str,
    restore: Callable[[str], str | None] | None = None,
) -> list[PriorTranslation]:
    """第二层里能说明「库里这份简介就是它」的记录: 输出 (还原占位符后) 就是库里的简介, 或输入哈希就是当前原文 (``input_hash``) 的那条;
    别的记录 (同片别的原文、旧译文) 不算."""
    wanted = existing_plot.strip()

    def describes(sha: str, rec: PriorTranslation) -> bool:
        if sha == input_hash or rec.output.strip() == wanted:
            return True
        restored = restore(rec.output) if restore is not None else None
        return restored is not None and restored.strip() == wanted

    return [rec for sha, rec in plot_records.items() if describes(sha, rec)]


def _existing_plot_rank(
    plot_records: Mapping[str, PriorTranslation],
    existing_plot: str,
    input_hash: str,
    restore: Callable[[str], str | None] | None = None,
) -> int:
    """库里已有简介译文的等级 (``llm/cache.py basis_rank``), 按 ``_existing_plot_records``; 没有这样的记录按最低档."""
    ranks = [basis_rank(rec.basis) for rec in _existing_plot_records(plot_records, existing_plot, input_hash, restore)]
    return max(ranks, default=BASIS_RANK[BASIS_UNKNOWN])


def _existing_plot_translated_at(
    plot_records: Mapping[str, PriorTranslation],
    existing_plot: str,
    input_hash: str,
    restore: Callable[[str], str | None] | None = None,
) -> str | None:
    """(fork) 库里已有简介译文最新一条记录的译文时间 (按 ``_existing_plot_records``); 没有记录或时间不详为 None."""
    times = [
        (parsed, rec.translated_at)
        for rec in _existing_plot_records(plot_records, existing_plot, input_hash, restore)
        if (parsed := _parse_time(rec.translated_at)) is not None and rec.translated_at
    ]
    return max(times)[1] if times else None


def _parse_time(value: str | None) -> datetime | None:
    """ISO 8601 时间 (不带时区按 UTC); 空或读不出为 None."""
    if not value:
        return None
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError:
        return None
    return parsed if parsed.tzinfo is not None else parsed.replace(tzinfo=UTC)


def _later(value: str | None, than: str | None) -> bool:
    """(fork) ``value`` 晚于 ``than``; 任一不详或读不出为 False."""
    left, right = _parse_time(value), _parse_time(than)
    return left is not None and right is not None and left > right


def _prior_plots(prior: Metadata | None) -> list[str]:
    """库里各网上来源快照里的简介原文 (旧原文; 基线判断用). 旧 NFO 的简介不算 (它不是原文).

    (fork) 快照存来源原文, 套话在取值时才去: 原样与去掉套话后的两种写法都列出 -- 缓存里的旧译文行可能是按其中任一种译的
    (清理规则改过之前送翻译的是没去干净的原文).
    """
    if prior is None:
        return []
    plots = [
        snap.get("plot")
        for key, snap in (prior.raw or {}).items()
        if isinstance(snap, Mapping) and key.split(":", 1)[0] != NFO_SOURCE
    ]
    forms: list[str] = []
    for plot in plots:
        if not isinstance(plot, str):
            continue
        for form in (plot, strip_promo_boilerplate(plot)):
            if form and form.strip() and form.strip() not in forms:
                forms.append(form.strip())
    return forms


def _source_had_boilerplate(prior: Metadata | None) -> bool:
    """(fork) 库里简介的来源站快照里的原文带着现在的规则会去掉的套话 (库里的译文可能连声明一起译了)."""
    if prior is None:
        return False
    source = str((prior.field_sources or {}).get(str(MetadataField.PLOT)) or "").split(",")[0]
    if not source or source.split(":", 1)[0] == NFO_SOURCE:
        return False
    raw = prior.raw or {}
    snapshot = raw.get(source) or raw.get(source.split(":", 1)[0])
    plot = snapshot.get("plot") if isinstance(snapshot, Mapping) else None
    return isinstance(plot, str) and (strip_promo_boilerplate(plot) or "").strip() != plot.strip()


def _note_unmask_needed() -> None:
    """(fork) 离线重算里裁决请求失败: 记下仍要模型 (``adjudicate:unmask``), 自动补算才会再试."""
    gate = offline.current_gate()
    if gate is not None and "adjudicate:unmask" not in gate.needs_model:
        gate.needs_model.append("adjudicate:unmask")


def _unmask_blocked() -> bool:
    """(fork) 当前离线闸门不放行, 且这次打码还原的大模型裁决被它拦下 (``adjudicate:unmask``)."""
    gate = offline.current_gate()
    return gate is not None and not gate.allow_calls and "adjudicate:unmask" in gate.needs_model


def _source_plot(prior: Metadata | None) -> str | None:
    """库里简介的来源站 (``field_sources['plot']``) 在库里快照里的原文: 判断「原文没变」只认它 (``ScrapeHandler._keep_existing_plot``).
    来源是旧 NFO / 不明、快照里没有原文时为 ``None``."""
    if prior is None:
        return None
    source = str((prior.field_sources or {}).get(str(MetadataField.PLOT)) or "").split(",")[0]
    if not source or source.split(":", 1)[0] == NFO_SOURCE:
        return None
    raw = prior.raw or {}
    snapshot = raw.get(source) or raw.get(source.split(":", 1)[0])
    plot = snapshot.get("plot") if isinstance(snapshot, Mapping) else None
    if not isinstance(plot, str):
        return None
    cleaned = strip_promo_boilerplate(plot)  # (fork) 与取值同口径
    if (cleaned or "").strip() != plot.strip():
        # (fork) 快照里有宣传套话: 库里的译文可能是按没去套话的原文 (清理规则改之前) 译的, 不能凭原文相同就认定没变; 只认第二层的输入哈希
        return None
    return cleaned.strip() if cleaned and cleaned.strip() else None


def _lock_field(name: str) -> MetadataField | None:
    """锁名转字段; 不认识的锁名 (旧版本遗留) 返回 None."""
    try:
        return MetadataField(name)
    except ValueError:
        return None


def _image_redo_followups(
    payload: ScrapePayload, variant: str, metadata_id: int, fields: Sequence[str]
) -> list[FollowupTask]:
    """(fork) 离线采用后图片现值已不在当前候选里 (``fields``): 「只重做图片」的刮削后继, 按库里快照重挑并下载, 不为它请求来源站; 不整理."""
    if not fields:
        return []
    current().info("offline adopt queues image redo", number=payload.number, fields=list(fields))
    redo = ScrapePayload(
        number=payload.number,
        content_type=payload.content_type,
        variant=variant,
        media_file_id=payload.media_file_id,
        parts={ScrapePart.images},
        no_organize=True,
    )
    return [
        FollowupTask(
            key=f"image-redo:{metadata_id}",
            task_type=TaskType.SCRAPE,
            payload=redo.model_dump(mode="json"),
            priority=-1,
        )
    ]


def _clean_kept_plot(result: AggregateResult, prior: Metadata | None, kept: Collection[MetadataField]) -> bool:
    """(fork) 要保持库里现值的简介 (``kept`` 含简介) 去过宣传套话后与库里不同时: 去过的库里值与库里的来源填回 ``result``, 返回真 (写库照写这份,
    不列入 ``keep_fields``). 保持的是库里的值, 不是旧 NFO 快照的值; 套话规则只在取值时用, 库里留下的旧值也照现行规则去, 否则规则改过后永远去不掉."""
    if prior is None or not prior.plot or MetadataField.PLOT not in kept:
        return False
    cleaned = strip_promo_boilerplate(prior.plot)
    if not cleaned or cleaned.strip() == prior.plot.strip():
        return False
    result.metadata.plot = cleaned
    if source := (prior.field_sources or {}).get(str(MetadataField.PLOT)):
        result.field_sources[str(MetadataField.PLOT)] = source
    return True


def _legacy_nfo_fields(field_sources: Mapping[Any, str]) -> list[MetadataField]:
    """取值来自旧 NFO (``local_nfo``) 的字段: 只在网上一个来源都没有时才会出现. 旧 NFO 不是可信来源 (用户 2026-12-19 定), 已有条目写库时
    这些字段保持库里现值 (不覆盖、不清空, 见 ``upsert_metadata`` 的 ``keep_fields``); 新建条目不受影响."""
    out: list[MetadataField] = []
    for name, source in field_sources.items():
        if str(source).split(",")[0].split(":", 1)[0] != NFO_SOURCE:
            continue
        try:
            field = MetadataField(str(name))
        except ValueError:
            continue
        if field in KEEPABLE_FIELDS:
            out.append(field)
    return out


UNSUPPLIED_KEEP_FIELDS: tuple[MetadataField, ...] = (
    MetadataField.TITLE,
    MetadataField.PLOT,
    MetadataField.STUDIO,
    MetadataField.PUBLISHER,
    MetadataField.RELEASE,
    MetadataField.RUNTIME,
    MetadataField.DIRECTORS,
    MetadataField.TAGS,
)
"""(fork) 网上来源一个都没给值时保持库里现值的字段 (``_unsupplied_kept_fields``). 演员 (网上没有名单时标「演员不详」, 用户 12-17 定) 与
系列 (网上没有就留空, 用户 12-16 定) 有自己的口径, 不在其内."""


def _written_unverified(result: AggregateResult, source: str, snapshot: Any) -> bool:
    """(fork, Q579) 库里的值是不是以前把没核实的兜底结果写进去的: 这次它仍没核实, 库里的快照也带着「兜底结果没印证」的存疑标记
    (以前通过过核对的值不算: 主链一时取不到时它也会落到没参照, 不能因此清掉)."""
    if source.split(",")[0] not in result.unverified_keys or not isinstance(snapshot, Mapping):
        return False
    mark = snapshot.get(IDENTITY_MARK)
    return isinstance(mark, Mapping) and RESCUE_UNVERIFIED_DIMENSION in (mark.get("dimensions") or ())


def _unmatched_user_warnings(result: AggregateResult) -> list[str]:
    """(fork, Q591) 手改锁定的值与所有来源都对不上: 任务上说出来."""
    if result.witness is None or result.witness.get("decision") != str(WitnessDecision.UNMATCHED):
        return []
    sites = "、".join(result.witness.get("opposing") or [])
    return [f"你手改锁定的值与所有来源都对不上 ({sites}), 已记身份待审: 是同一部就选「是网上那部」, 不是就改番号"]


def _unsupplied_kept_fields(
    result: AggregateResult,
    prior: Metadata | None,
    chains: Mapping[MetadataField, Sequence[str]],
    skip: Collection[str] = (),
) -> list[MetadataField]:
    """(fork) 已有条目里网上来源一个都没给值的字段: 保持库里现值 (不覆盖、不清空、不改记来源), 就地把库里的值与来源填回 ``result``, 返回这些字段
    (写库时列入 ``keep_fields``). 旧 NFO 不是可信来源 (用户 2026-12-19 定): 不拿它供值, 也不因为它不算数就把库里已有的值清掉; 只有网上来源给了值
    才替换. 旧 NFO 的值按字段兜底 (清单 A-16): 库里取自旧 NFO 的值只在网上来源一个都没给这个字段的值时保持 (不加锁, 来源照记旧 NFO),
    网上一给值就换; 标签、系列不保持 (``NFO_NEVER_FIELDS``, 清单 A-41 / 用户 12-16 定). 「给了值」看这次聚合用的网上快照里该字段链 (``chains``) 上的站 (不含旧 NFO 与这次被排除 / 搁置的站): 有站给了值却被规则挡下
    (属性类标签、厂牌抄片商之类) 算给了值, 照规则的结果写; 链外的兜底站 / 存档站只补它被允许补的字段 (例如只补片长), 它快照里别的字段不算.
    库里值的来源站这次被排除 / 搁置 (另一部片) 时不保持. ``skip`` 是锁着 / 范围外的字段 (锁名), 它们本来就不动."""
    if prior is None or prior.id is None:
        return []
    barred = {str(item["site"]) for item in (*result.excluded_sources, *result.held_sources)}
    online = [
        (key.split(":", 1)[0], snapshot)
        for key, snapshot in result.raw.items()
        if key.split(":", 1)[0] != NFO_SOURCE
        and key not in result.unverified_keys  # (fork, Q579) 没核实的兜底结果不算「给了值」
        and key.split(":", 1)[0] not in barred
        and key not in barred
        and site_state(snapshot) not in BARRED_STATES
    ]
    stored_sources = prior.field_sources or {}
    kept: list[MetadataField] = []
    for field in UNSUPPLIED_KEEP_FIELDS:
        name = str(field)
        if name in skip or getattr(result.metadata, name, None) not in (None, "", []):
            continue
        stored = getattr(prior, name, None)
        if stored in (None, "", []):
            continue
        chain = set(chains.get(field, ()))
        if any(site in chain and snapshot.get(name) not in (None, "", []) for site, snapshot in online):
            continue
        source = stored_sources.get(name)
        if source:
            site = source.split(",")[0].split(":", 1)[0]
            if site == NFO_SOURCE and field in NFO_NEVER_FIELDS:
                continue  # (fork) 旧 NFO 的标签、系列一概不保持 (清单 A-41)
            snapshot = (prior.raw or {}).get(source) or (prior.raw or {}).get(site)
            if site in barred or source in barred or site_state(snapshot) in BARRED_STATES or conflict_barred(snapshot):
                continue  # 库里的值取自这次判为另一部片的站: 不保持
            if _written_unverified(result, source, snapshot):  # (fork, Q579)
                continue
            result.field_sources[name] = source
        setattr(result.metadata, name, list(stored) if isinstance(stored, list) else stored)
        if field is MetadataField.RELEASE:  # 实体日 / 配信日跟着发售日一起保持 (它们没有单独的锁, 写库照写这里的值)
            result.metadata.release_physical = result.metadata.release_physical or prior.release_physical
            result.metadata.release_digital = result.metadata.release_digital or prior.release_digital
        kept.append(field)
    return kept


def _keep_stored_series(result: AggregateResult, prior: Metadata | None, skip: Collection[str] = ()) -> bool:
    """(fork) 库内系列统计读取失败 (``SeriesCensus.unavailable``) 时, 把库里的系列与来源填回 ``result``; 返回是否保持 (调用方列入
    ``keep_fields``). 这次的系列取自官方来源时照写 (清单 A-20, 它不靠库内统计). 锁着 / 范围外 (``skip``)、库里没有值、值取自旧 NFO (清单 A-41) 或这次判为另一部片的站时不保持."""
    name = str(MetadataField.SERIES)
    if prior is None or prior.id is None or name in skip or not prior.series:
        return False
    taken = str(result.field_sources.get(name) or "")
    if result.metadata.series and taken.split(",")[0].split(":", 1)[0] in OFFICIAL_ACTOR_SITES:
        return False
    source = (prior.field_sources or {}).get(name)
    if source:
        site = source.split(",")[0].split(":", 1)[0]
        barred = {str(item["site"]) for item in (*result.excluded_sources, *result.held_sources)}
        snapshot = (prior.raw or {}).get(source) or (prior.raw or {}).get(site)
        if site == NFO_SOURCE or site in barred or source in barred or _written_unverified(result, source, snapshot):
            return False
        if site_state(snapshot) in BARRED_STATES or conflict_barred(snapshot):
            return False
        result.field_sources[name] = source
    else:
        result.field_sources.pop(name, None)
    result.metadata.series = prior.series
    return True


@dataclasses.dataclass(frozen=True)
class _Withdrawal:
    """(fork) 保持库里现值的字段里要撤下的部分 (``aggregate/barred.py``): ``images`` 已就地写进 ``result.metadata``; ``fields`` 改为照写."""

    images: frozenset[MetadataField] = frozenset()
    fields: frozenset[MetadataField] = frozenset()
    links: bool = False

    @classmethod
    def of(
        cls,
        result: AggregateResult,
        prior: Metadata | None,
        raw: Mapping[str, Any],
        *,
        images_kept: Collection[MetadataField],
        values_kept: Collection[MetadataField],
        links_kept: bool,
        locked: Collection[str],
    ) -> _Withdrawal:
        """``raw`` 是这次要写的快照, 与库里的合起来判哪些站被排除. ``images_kept``: 图片字段里保持现值的; ``values_kept``: 需要模型而保持现值的;
        ``links_kept``: 外部 ID 与来源网址保持现值. 锁定的字段 (``locked``) 不动."""
        if prior is None or prior.id is None:
            return cls()
        merged = {**(prior.raw or {}), **raw}
        images: set[MetadataField] = set()
        for name, value in withdrawn_images(prior, merged, result.metadata, locked).items():
            field = MetadataField.EXTRAFANART if name == "extrafanart_urls" else MetadataField(name)
            if field in images_kept:
                setattr(result.metadata, name, value)
                images.add(field)
        values = barred_fields(prior, merged, [f for f in values_kept if str(f) not in locked])
        links = withdrawn_links(prior, merged) if links_kept else {}
        if links:
            result.metadata.external_ids = links.get("external_ids", dict(prior.external_ids or {}))
            result.metadata.source_urls = links.get("source_urls", dict(prior.source_urls or {}))
        if images or values or links:
            current().info(
                "withdrawing values taken from an excluded source",
                number=prior.number,
                fields=sorted(map(str, images | values)) + sorted(links),
            )
        return cls(images=frozenset(images), fields=frozenset(images | values), links=bool(links))


def _nfo_summary(snapshot_import: SnapshotImport | None) -> dict[str, Any] | None:
    """离线重算: 旧 NFO 快照兜底的摘要 (兜底取了旧 NFO 的字段); 没有旧 NFO 快照时 ``None``."""
    if snapshot_import is None:
        return None
    outcome = snapshot_import.outcome
    if outcome is None:
        return {"compared": False}
    return {"compared": True, "filled": [str(f) for f in outcome.filled]}


def _unverified_sites(
    sites_queried: Sequence[str],
    failed_sites: Sequence[str],
    outcomes: Sequence[SiteOutcomeRecord],
    not_requested: Collection[str] = (),
) -> set[str]:
    """这次没能核对成的站 (站名, 不含语言后缀): 失败原因不是 not_found、且没有任何节点成功. 查不出原因的失败按没核对成算.

    ``not_requested`` 是没发请求的站 (冻结的、``skip_reasons`` 里的: 按需站没触发 / 熔断 / 账号停用 / 预算用尽 / 逐请求闸门拦下): 没核对过,
    沿用上次的身份差异行, 不能当成「核对过」或「没查询」清掉."""
    reasons = {row.site: row.reason for row in outcomes}
    failed = set(failed_sites)
    ok: set[str] = set()
    bad: set[str] = set()
    for key in sites_queried:
        site = key.split(":", 1)[0]
        if key not in failed or reasons.get(key) in _CHECKED_FAILURES:
            ok.add(site)
        else:
            bad.add(site)
    return (bad - ok) | {name.split(":", 1)[0] for name in not_requested}


def sibling_hint(chosen: Metadata, variant: str) -> SearchHint | None:
    """(fork) 同号多条目时的查询线索, 与刮削同一套 (给 r18 换库比对用)."""
    return ScrapeHandler._build_hint(chosen, variant)
