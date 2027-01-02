import asyncio
import re
import time
import unicodedata  # (fork) javdatabase 罗马字查找名 (_ascii_fold 用)
from collections.abc import Collection, Mapping
from contextlib import nullcontext
from contextvars import ContextVar
from dataclasses import dataclass, field, replace  # (fork)
from datetime import UTC, datetime, timedelta
from functools import partial
from typing import TYPE_CHECKING, Any, Protocol
from urllib.parse import urlsplit

from pydantic import ValidationError
from structlog.contextvars import bind_contextvars

from ..aggregate import first_known_gender, merge_actor_scrape_result
from ..aggregate.actor_avatar import (  # (fork)
    bad_avatar,
    is_xslist_image,
    order_avatars,
    prune_xslist,
    xslist_wanted,
)
from ..aggregate.actor_conflict_settle import user_decided  # (fork)
from ..aggregate.actor_dup import normalize_id  # (fork) wikidata 按编号查人
from ..aggregate.actor_fill_only import apply_fill_only  # (fork)
from ..aggregate.actor_id_vote import is_foreign_page, settle_provider_ids  # (fork)
from ..aggregate.actor_identity import (
    BIRTHDAY_CONTRADICTION_YEARS,
    PAGE_MIXED,
    SHARED_PAGE,
    SINGLE_SOURCE_REVIEW_FIELDS,
    VOTE_FIELDS,
    Evidence,
    FieldVote,
    FilmRefs,
    LibraryValue,
    PageClaim,
    PriorVerdict,
    Resolution,
    SiteStatus,
    assess_film_overlap,
    far_birthday_name,
    fold_number,
    identity_key,
    is_verified_spelling,
    known_name_origins,
    library_values,
    merge_actor_checked,
    page_entity_names,
    prior_anchor_eligible,
    prior_anchor_sites,
    resolve_site_results,
    snapshot_fingerprint,
    stored_values,
    unproven_films,
)
from ..aggregate.actor_identity_rules import (  # (fork)
    AUTO_VIRTUAL_SOURCE,
    GenderVerdict,
    IdentityRules,
    decide_virtual_gender,
    infer_gender,
    is_anonymous_name,
)
from ..aggregate.actor_split import SplitPlan, is_mixed_page
from ..aggregate.actor_unverified import COMPILATION_ACTORS  # (fork)
from ..aggregate.actor_vote import (
    minority_conflicts,
    outside_height_dissent,
    still_opposed,
)  # (fork)
from ..aggregate.actor_withdraw import WithdrawPlan  # (fork)
from ..aggregate.alias_hygiene import clean_site_aliases
from ..aggregate.birthday_precision import PlaceholderTable  # (fork)
from ..aggregate.models import FetchAttempt, SiteObservation
from ..aggregate.name_strength import is_generic_name, is_weak_name
from ..aggregate.page_claims import own_page_ids  # (fork)
from ..aggregate.stale import (
    StalePlan,
    merge_raw_keep_stale,
    retry_decision,
    stale_marks,
    stale_sites,
)
from ..crawlers.actor import ActorCrawler, ActorFetcher, ActorMetadata, filter_sites_for_gender
from ..crawlers.actor.base import film_window_start, known_site_ids, searched_urls  # (fork, Q230)
from ..crawlers.actor.known_person import current_person, known_person  # (fork)
from ..crawlers.actor.sites.minnano import is_minnano_thumbnail, minnano_alias_scopes  # (fork)
from ..crawlers.cast_names import cast_roster_scope  # (fork)
from ..crawlers.http import collect_details  # (fork)
from ..crawlers.minnano_reuse import known_minnano_url  # (fork)
from ..crawlers.parsing import is_same_name  # (fork)
from ..crawlers.priority_lock import fetch_as_actor
from ..crawlers.queue_clock import QueueClock  # (fork)
from ..crawlers.site_roles import is_actor_image_site, is_actor_profile_site
from ..crawlers.stashbox.site import is_stashbox_image  # (fork)
from ..db.actor_person import (
    actor_to_aggregated,
    apply_aggregated_to_actor,
    filter_locked_person_data,
    locked_fields_of,
)
from ..db.actor_recheck import actor_recheck_scope
from ..db.models import (
    Actor,
    ActorFieldReviewKind,
    ActorFieldReviewStatus,
    FacetDedupSource,
    FacetDedupStatus,
    FacetKind,
    TaskType,
)
from ..db.repo_types import FacetChange, FacetGroupDraft, FacetRename, MetadataFacetChange
from ..db.repos import ActorFieldReviewDraft, ActorIdentityDraft
from ..db.repos.actor_field_reviews import (
    AUTO_MAJORITY,
    AUTO_PRIORITY,
    FANZA_REVIEW_FIELD,
    draft_fingerprint,
    is_manual_resolution,
)
from ..db.repos.actor_unmerge import MergeStuck  # (fork)
from ..db.repos.facet_helpers import gender_source_label
from ..enum_text import enum_text  # (fork)
from ..enums import LIBRARY_SITE, ActorField, ActorGender, MetadataField, SiteName
from ..lineage.rule_changes import processed_before_latest_rule  # (fork)
from ..media.images import probe_oriented_size  # (fork)
from ..media.placeholders import size_policy_from_config
from ..media.rejections import retry_scope  # (fork)
from ..net.anon_wall import SKIP_DETAILS_ALL as SKIP_DETAILS
from ..net.errors import BROWSER_PAUSED_DETAIL, FailureReason, SourceError, attempt_marks
from ..net.proxy_pool import ExitRouter  # (fork)
from ..net.recording import clear_exit, last_exit
from ..net.site_session import backfill_share_scope  # (fork)
from ..net.urls import normalize_detail_url
from ..observability import current, get_task_id, invoke_source
from ..observability.models import SiteOutcomeKind
from ..parsing.actor_name import normalize_actor_name
from ..parsing.bio_text import corrected_birthday, not_intro_tagline  # (fork)
from ..parsing.placeholder import is_placeholder
from ..sources import runtime as sources_runtime
from ..sources.actor_answers import (  # (fork) 查无记忆与打断续做
    ActorAnswer,
    TaskAnswers,
    answers_of_task,
    asked_keys,
    encode_asked,
    load_actor_answers,
    miss_ttl,
    still_missing,
)
from ..sources.answered import REMEMBERED_MISS  # (fork)
from ..sources.reparse_actor import reparse_before_recompute  # (fork)
from ..sources.resource_context import ResourceSites, resource_context
from ..utils.language import needs_llm_translation
from ..utils.name_variants import ReadingSource  # (fork) javdatabase 罗马字查找名
from ..utils.refusal import is_translation_refusal
from . import (
    backfill_run,
    site_failures,  # (fork)
)
from .actor_alias_clean import APPLIED_BY as ALIAS_CLEAN_APPLIED_BY  # (fork)
from .actor_alias_clean import (  # (fork)
    AliasDrop,
    AliasRebase,
    new_batch_id,
    stored_minnano_page,
    stored_minnano_work_titles,
)
from .actor_avatar import pick_avatars, reject_borrowed_image  # (fork)
from .actor_borrowed_name import (  # (fork)
    DECLINE_PREFIX,
    blocked_by_rival,  # (fork)
    borrowed_pages,
    decline_basis,
    reopen_page_only_declines,
)
from .actor_cast_namesake import alike_names, describe_votes, miscredit_merge, namesake_merge, pair_votes  # (fork)
from .actor_costar_recheck import recheck_costars_for_actor  # (fork)
from .actor_defer import (  # (fork)
    DEFERRABLE_SITES,
    QUEUE_CAP_DETAIL,
    alias_followups,
    cap_for,
    deferred_followups,
    fetch_with_queue_cap,
)
from .actor_fill_gate import FILL_FIELDS, fill_reason, held_fill_sites  # (fork)
from .actor_first_fetch import note_first_fetches, refund_unsent  # (fork)
from .actor_javdb_gate import holds_javdb, javdb_reason  # (fork)
from .actor_kept_birthday import kept_birthday_of, with_kept_birthday  # (fork)
from .actor_known_person import known_person_of  # (fork)
from .actor_minnano_overview import add_stored_minnano_overview, withdraw_emptied_overview  # (fork)
from .actor_mixed_pages import pages_of_two_people  # (fork)
from .actor_name_overlap import record_name_overlap  # (fork)
from .actor_official_name import drop_year_marker, unify_official_name  # (fork)
from .actor_organize_followup import requeue_organize_for_actor
from .actor_overview_translate import overview_translate_followups
from .actor_profile_fix import fix_profile  # (fork)
from .actor_refresh import snapshot_unchanged  # (fork)
from .actor_site_backfill import (  # (fork)
    BACKFILL_PRIORITY,
    SITE_BACKFILL_PRIORITY,
    avbase_credit_mark,
    avbase_renamed_mark,
    idle_mark,  # (fork)
    page_mark,
)
from .actor_stage_name import StageNameUpdater, is_actor_scraped
from .actor_stored_credit import refresh_stored_credit  # (fork)
from .actor_withdraw import WithdrawOutcome, page_disproved, untrusted_sites_of, withdraw_untrusted  # (fork)
from .birthday_placeholders import load_placeholder_table  # (fork)
from .cast_roster import CastRosterCache  # (fork)
from .models import ActorPushPayload, ActorScrapePayload, ActorScrapeResult, CacheKind
from .nfo_follow import follow_nfo
from .performer_flag_sync import queue_performer_flag_recompute  # (fork)
from .protocol import FollowupTask, TaskHandler, TaskResult

if TYPE_CHECKING:
    from collections.abc import Iterable, Mapping, Sequence

    from ..config import HotSettings
    from ..config.manager import ActorScrapingConfig
    from ..db.repository import Repository
    from ..media import ResourceStore
    from ..net.http import WebClient


# 仅「名字未命中」可以换下一个查找名; 其余失败属于站点级故障, 换名会向同一站点重复发出请求.
_LOOKUP_MISS_REASONS = frozenset({FailureReason.NOT_FOUND, FailureReason.NO_USABLE_METADATA})


_PAUSED_SITES: ContextVar[set[str] | None] = ContextVar("actor_paused_sites", default=None)
"""(fork) 本任务里因来源被失败暂停而没请求成的站 (``_fetch_site`` 记)."""
_PAUSE_LEFT: ContextVar[dict[str, float] | None] = ContextVar("actor_pause_left", default=None)
"""(fork) 其中整站暂停的站还要暂停多少秒."""


class ActorCrawlerFactoryLike(Protocol):
    async def get_actor_crawlers(self, names: Iterable[str]) -> Mapping[str, ActorFetcher]: ...


def _not_configured(crawler: object | None) -> str | None:
    """站点缺必需设置的原因 (没有 ``not_configured_reason`` 的抓取器、测试替身一律当可用)."""
    check = getattr(crawler, "not_configured_reason", None)
    if not callable(check):
        return None
    reason = check()
    return reason if isinstance(reason, str) else None


def _same_profile(page: ActorMetadata, actor: Actor | None, aliases: Sequence[str]) -> bool:
    """(fork) 页面资料和她逐项吻合: 身高不冲突, 且页面列着她的另一个名字 (主名与通用名不算), 或完整生日一样并且两边身高都有、相同
    (生日不能单独认人)."""
    if actor is None or (page.height and actor.height and page.height != actor.height):
        return False
    day = str(page.birthday or "")
    if page.height and actor.height and len(day) == 10 and "-00" not in day and str(actor.birthday or "") == day:
        return True
    main = identity_key(page.name or "")
    listed = {identity_key(n) for n in page.aliases if n and not is_generic_name(n)} - {"", main}
    return bool(listed & {identity_key(n) for n in aliases})


class ActorScrapeHandler(TaskHandler[ActorScrapePayload, ActorScrapeResult]):
    """按 Actor 查找名顺序访问资料来源 / 头像来源, 以本次结果写回.

    站点之间并发, 站内按查找名串行; 性别未知时被性别裁掉的站暂缓, 由第一段学到的性别决定是否补查.
    """

    def __init__(
        self,
        repo: Repository,
        factory: ActorCrawlerFactoryLike,
        resource_store: ResourceStore,
        pipeline_config: HotSettings,
        web_client: WebClient | None = None,
        reading_source: ReadingSource | None = None,  # (fork) javdatabase 罗马字查找名
    ):
        super().__init__(payload_t=ActorScrapePayload, result_t=ActorScrapeResult)
        self._reading_source = reading_source  # (fork)
        self._repo = repo
        self._factory = factory
        self._config = pipeline_config
        self._resource_store = resource_store
        self._web_client = web_client
        self._stage_names = StageNameUpdater(repo, pipeline_config)
        self._cast_roster = CastRosterCache(repo)  # (fork)

    def failure_result(self, payload: ActorScrapePayload) -> ActorScrapeResult | None:
        """抓取之后崩掉时, 站点明细仍要能看到."""
        outcomes = current().site_outcomes(include_unqueried=True)
        if not outcomes:
            return None
        return ActorScrapeResult(
            actor_id=payload.actor_id,
            field_sources={},
            failed_sites=[row.site for row in outcomes if row.outcome is SiteOutcomeKind.FAILED],
            image_count=0,
            outcomes=outcomes,
        )

    async def handle(self, payload: ActorScrapePayload) -> TaskResult[ActorScrapeResult]:
        """刮削一个演员; 结束时 (成功、失败、抛错都算, 取消不算) 记下刮削时间, 并给被「演员资料未刮削」挡住的影片补排整理."""
        if payload.backfill and not backfill_run.active(self._config):  # (fork) 开关关掉后排着的补问不发请求
            # 空闲补抓排的撤掉记录, 开关再打开时能重新排
            await self._repo.forget_site_backfills([idle_mark(payload.actor_id, str(s)) for s in payload.only_sites])
            off = ActorScrapeResult(
                actor_id=payload.actor_id, field_sources={}, failed_sites=[], image_count=0, skipped="backfill_off"
            )
            return TaskResult(success=True, result=off)
        paused: set[str] = set()
        token = _PAUSED_SITES.set(paused)  # (fork)
        pause_left: dict[str, float] = {}
        left_token = _PAUSE_LEFT.set(pause_left)  # (fork)
        try:
            if payload.reparse_sites or payload.fetch_absent_sites:  # (fork) 解析改了: 先用存着的原文重新解析
                await reparse_before_recompute(
                    self._repo,
                    payload.actor_id,
                    payload.reparse_sites,
                    payload.refetch_sites,
                    BACKFILL_PRIORITY,
                    payload.fetch_absent_sites,
                )
            with backfill_share_scope(payload.daily_share):  # (fork) 缺项补问自己的每天份额
                result = await self._scrape_settled(payload)
        except asyncio.CancelledError:
            raise
        except Exception:
            await self._finished(
                payload.actor_id, organize=not (payload.no_organize or payload.offline), stamp=not payload.offline
            )
            raise
        finally:
            _PAUSED_SITES.reset(token)
            _PAUSE_LEFT.reset(left_token)
        result.paused_sites = tuple(sorted(paused & {str(s) for s in payload.only_sites}))
        result.pause_left = {site: left for site, left in pause_left.items() if site in result.paused_sites}
        if result.postpone is not None:
            if not result.followups:
                return result  # (fork) 原样放回队列: 不记刮削时间、不重判
            result.postpone = None  # 这次另做了事 (拆分 / 改名后的重核): 照常完成, 暂停的站走下面的后继
        if result.paused_sites and result.success:
            _add_followups(result, [_paused_followup(payload, result.paused_sites)])
        stamp = True
        if (
            payload.offline
        ):  # (fork, 审计 P3) 离线重算只给真处理过的演员盖章: 跳过的 / 失败的 / 没有真站点快照的不算「已按新规则处理」
            done = result.success and not (result.result is not None and result.result.skipped)
            stamp = done and await self._has_profile_snapshot(payload.actor_id)
        await self._finished(payload.actor_id, organize=not (payload.no_organize or payload.offline), stamp=stamp)
        return result

    async def _clean_aliases(
        self, actor: Actor, aliases: Sequence[str], rec: Any, resolution: Resolution | None = None
    ) -> tuple[list[str], list[str]]:
        """(fork, 审计 P6) ``aggregate/alias_hygiene.clean_site_aliases``: 另一位演员的展示名按库里查 (通用名不算). 返回 ``(留下的, 拦下的)``.

        (fork, 用户 12-21 第 2 轮) 她已证实名字 (``Resolution.verified_names``) 本身与它的假名 / 罗马字写法不拦; 通用名正好是另一位的展示名、
        那位的生日与她的强来源年份差 5 年以上的也拦; 生日与强来源差 5 年以上的页面的主名不写 (``far_birthday_name``)."""
        verified = resolution.verified_names if resolution is not None else ()
        strong = resolution.strong_birth_year if resolution is not None else None
        others: set[str] = set()
        former: set[str] = set()  # (fork) 别的演员署过作品的旧名, 本演员没收着的
        own = {identity_key(a) for a in await self._repo.get_actor_aliases(actor.id or 0)}
        far: list[str] = []
        for alias in dict.fromkeys(aliases):
            key = identity_key(alias)
            if not key or is_verified_spelling(alias, verified):
                continue
            if resolution is not None and far_birthday_name(alias, resolution):
                far.append(alias)
                continue
            for other in await self._repo.find_actors_like_name(alias, exclude_id=actor.id):
                if other.id == actor.id or other.id is None:
                    continue
                if identity_key(other.name) != key:
                    if key not in own and await self._former_name_of(other, key):
                        former.add(key)
                    continue
                if not is_generic_name(other.name):
                    others.add(key)
                elif (
                    strong is not None
                    and (years := _snapshot_birth_years(other))
                    and all(abs(year - strong) >= BIRTHDAY_CONTRADICTION_YEARS for year in years)
                ):
                    far.append(alias)  # 通用名正好是另一位的展示名, 两人生日差 5 年以上: 是那一位的名字
                    break
        kept, dropped = clean_site_aliases(actor.name, [a for a in aliases if a not in far], others, former)
        dropped += [(name, "far_birthday") for name in far]
        if dropped:
            rec.info("site aliases filtered", dropped=[{"name": n, "reason": r} for n, r in dropped])
        # 只有别人的名字交给回撤; 重复写法 / 与展示名同键 / 含系列词的只是这次不重复写, 库里已有的不撤
        return kept, [name for name, reason in dropped if reason in ("other_actor_display_name", "far_birthday")]

    async def _former_name_of(self, other: Actor, key: str) -> bool:
        """(fork) ``key`` 是 ``other`` 的旧名: 她收着这个别名, 且署着它出过作品 (avbase 作品表或库里影片署名).
        只是别名相同、两边都没在作品上署过的不算 (同名写法照记, 查重靠它认出通用的短名与并错的页)."""
        assert other.id is not None
        if not any(identity_key(a) == key for a in await self._repo.get_actor_aliases(other.id)):
            return False
        page = (other.raw or {}).get(str(SiteName.AVBASE))
        if isinstance(page, Mapping):
            for field in ("solo_credits", "original_credits", "credited_names"):
                if any(identity_key(str(name)) == key for name in page.get(field) or ()):
                    return True
        return any(identity_key(film.name or "") == key for film in await self._repo.get_actor_name_credits(other.id))

    async def _has_profile_snapshot(self, actor_id: int) -> bool:
        """库里有 sougouwiki 以外的站点快照 (``is_actor_scraped``): 只有艺名核对快照的演员没按档案处理过, 在线补刮还要排他."""
        actor = await self._repo.get_actor(actor_id)
        return actor is not None and is_actor_scraped(actor.raw)

    async def _romaji_names(self, names: Sequence[str]) -> list[str]:  # (fork) javdatabase 罗马字查找名
        """查找名里含汉字的那些在本地 r18dev 库里的罗马字读音 (只读本地库, 不发网络请求); 没有来源 / 查不到 / 出错都是空."""
        if self._reading_source is None or not names:
            return []
        try:
            found = await self._reading_source.readings(names, kind="actor")
        except Exception:
            current().warning("actor romaji lookup failed", exc_info=True)
            return []
        out: list[str] = []
        for name in names:
            for reading in found.get(name, ()):
                if reading.romaji:
                    folded = _ascii_fold(reading.romaji)
                    # 单词名 (Hinano / Sora) 会让 javdatabase 直取 /idols/<单词>/, 站上恰有同名条目就是错人: 只追加 2 词及以上的
                    if len(folded.split()) >= 2 and folded not in out:
                        out.append(folded)
        return out

    async def _finished(self, actor_id: int, *, organize: bool = True, stamp: bool = True) -> None:
        """``organize`` 为假 (自动排出的任务: 站点重试 / 离线重算 / 补抓, B7) 时只记刮削时间, 不补排整理; ``stamp`` 为假不记刮削时间 (离线重算没处理到的演员)."""
        try:
            if stamp and await self._repo.mark_actor_scraped(actor_id) and organize:
                await requeue_organize_for_actor(self._repo, self._config, actor_id)
        except Exception:
            current().warning("actor scrape follow-up failed", actor_id=actor_id, exc_info=True)
        try:  # (fork) 第六批 D 路: 演员页作品表有了, 重判挂着他名字的待审共演
            await recheck_costars_for_actor(self._repo, self._config, actor_id)
        except Exception:
            current().warning("actor costar recheck failed", actor_id=actor_id, exc_info=True)

    async def _scrape_settled(self, payload: ActorScrapePayload) -> TaskResult[ActorScrapeResult]:
        """(fork, 用户 12-21 第 2 轮) 刮削, 并把她自己只有等下一遍重算才会变的当场重核 (用库里快照离线做, 次数有上限):

        - 这次按最新艺名改了展示名: 身份判定是按旧展示名做的;
        - 这次回撤了字段: 计票时不可信来源的旧值还在库里当「库内值」, 回退的值也没按占位生日降精度;
        - 刮削中发生了合并: 影片变了.

        (审查第 3 轮) 牵连到的**别人**不在这里刮 (那位可能有自己的任务在跑, 中途被杀也会漏): 并进去的那一位、同在「可能同一人」待审里的、
        等着让出来的外部编号的, 由写入它的那个事务排成离线重算任务 (``db/actor_recheck.py``)."""
        with actor_recheck_scope(payload.actor_id, depth=payload.recheck, sync_nfo=payload.sync_nfo):
            before = await self._repo.get_actor(payload.actor_id)
            films = set(await self._repo.get_actor_film_numbers(payload.actor_id))
            restored = await self._undo_misfiled_merges(payload)  # (fork) 要在拆分之前
            await self._relink_stranded(payload)  # (fork)
            split_id, split_review = await self._split_mixed(payload)  # (fork)
            result = await self._scrape(payload)
            for other in restored:
                _add_followups(
                    result, await self._recheck_offline(other, "restored from a wrong merge", sync_nfo=payload.sync_nfo)
                )
            if split_review is not None:
                await self._repo.save_actor_split_review(payload.actor_id, split_review)
            if split_id is not None:
                _add_followups(
                    result,
                    await self._recheck_offline(split_id, "split from another actor", sync_nfo=payload.sync_nfo),
                )
            if before is None or not result.success:
                return result
            after = await self._repo.get_actor(payload.actor_id)
            if after is None:  # 她被并进了另一位: 那一位的重核已随合并排上
                return result
            await self._reassign_alias_films(payload)  # (fork)
            withdrawn = result.result is not None and bool(result.result.withdrawn_fields)
            merged = set(await self._repo.get_actor_film_numbers(payload.actor_id)) != films
            settled = await self._gender_settled(before, after)  # (fork, Q595)
            if after.name != before.name or withdrawn or merged or settled:
                reason = "renamed" if after.name != before.name else "fields withdrawn" if withdrawn else "films merged"
                if settled and not (after.name != before.name or withdrawn or merged):
                    reason = "gender settled"
                _add_followups(result, await self._recheck_offline(payload.actor_id, reason, sync_nfo=payload.sync_nfo))
            return result

    async def _fanza_doubt(
        self,
        actor: Actor,
        by_site: Mapping[str, ActorMetadata | None],
        resolution: Resolution,
        aliases: Sequence[str],
        *,
        offline: bool = False,
    ) -> ActorFieldReviewDraft | None:
        """(fork, Q529) 库里女优编号从没在她影片的官方署名里出现、官方署名给的又是别的号时, 看按库里编号取到的 DMM 女优页:
        页上是她 (名字、旧名或读音对得上她的名字 / 别名 / 身份核对通过的页面名字与别名, 或身份核对认了这一页) 就什么都不做; 页上是别人、
        或这一页还没取到, 记一行待审, **不换号** (复审必修 1): 改名后另登记的旧号、接口改版后名字不对、旧艺名没记进别名, 和号真挂错了
        在这一页上分不出来, 由用户定. 离线重算时还没有这一页的先不记 (登记另排了联网取一次, ``sources/reparse_actor``), 联网取过仍没有才记."""
        stored = (actor.provider_ids or {}).get("fanza")
        kept = normalize_id("fanza", stored)
        if actor.id is None or kept is None:
            return None
        accepted = [
            meta
            for site, status in resolution.status.items()
            if site != SiteName.DMM and status is SiteStatus.ACCEPTED and (meta := by_site.get(site)) is not None
        ]
        names = [actor.name, *aliases, *(meta.name for meta in accepted if meta.name)]
        page = by_site.get(SiteName.DMM)
        if page is not None and normalize_id("fanza", page.provider_ids.get("fanza")) != kept:
            page = None  # 不是按库里这个编号取的页
        own = [*names, *(alias for meta in accepted for alias in meta.aliases)]
        if page is not None and (
            resolution.status.get(SiteName.DMM) is SiteStatus.ACCEPTED or not is_foreign_page(page, stored, own)
        ):
            return None  # 页上是她
        if page is None and offline:
            return None
        if kept in await self._repo.get_actor_recorded_dmm_ids(actor.id):
            return None
        credits = await self._repo.get_actor_credit_id_sites(actor.id, names)
        if not credits or kept in credits:
            return None
        backers = [
            str(site)
            for site, meta in by_site.items()
            if site != SiteName.DMM
            and meta is not None
            and normalize_id("fanza", meta.provider_ids.get("fanza")) == kept
        ]
        seen = (
            f"按它取的 DMM 女优页写的是「{page.name}」, 不是她的名字或别名, 身份核对也没认这一页"
            if page is not None
            else "按它取的 DMM 女优页还没取到, 核对不了"
        )
        current().warning("actor fanza id doubtful", actor_id=actor.id, stored=kept, credited=sorted(credits))
        return ActorFieldReviewDraft(
            field=FANZA_REVIEW_FIELD,
            kind=ActorFieldReviewKind.CONFLICT,
            candidates={kept: backers, **{pid: sorted(sites) for pid, sites in sorted(credits.items())}},
            kept_value=kept,
            reason=(
                f"库里的 DMM 女优编号 {kept} 从没在她影片的官方署名里出现, 官方署名给的是 {'、'.join(sorted(credits))}; {seen}."
                " 可能是别人的号, 也可能是她改名前另登记的号: 请核对, 程序不自动换号"
            ),
        )

    async def _gender_settled(self, before: Actor, after: Actor) -> bool:
        """(fork, Q595) 性别是这次刮削里才定下的, 而有站因为「性别未知、没有作品佐证」没用上: 那次判定记下的输入指纹已是新性别,
        按指纹排复核的路径永远不会排, 当场重核."""
        if (
            getattr(before, "gender", None) is not ActorGender.UNKNOWN
            or after.gender is ActorGender.UNKNOWN
            or after.id is None
        ):
            return False
        rows = await self._repo.list_actor_identity_records(after.id)
        return any(row.status == SiteStatus.UNCHECKED for row in rows)

    async def _undo_misfiled_merges(self, payload: ActorScrapePayload) -> list[int]:
        """(fork) 靠错挂的片并进这位的两条官方记录由程序撤回 (``repos/actor_unmerge.py``); 返回建回的条目. 失败不挡刮削."""
        restored: list[int] = []
        try:
            min_films = self._config.actor_scraping.misfiled_merge_min_films
            for review_id, name, why in await self._repo.misfiled_merges(payload.actor_id, min_films=min_films):
                done = await self._repo.reverse_misfiled_merge(review_id, why)
                if isinstance(done, MergeStuck):
                    current().warning("actor merge cannot be reversed", review_id=review_id, reason=done.reason)
                    continue
                if done is None:
                    continue
                restored.append(done.restored_id)
                current().warning("actor merge reversed", restored=name, review_id=review_id, why=why)
                await follow_nfo(
                    self._repo, done.change, sync_nfo=payload.sync_nfo, enabled=self._config.facet_dedup.sync_nfo
                )
        except Exception:
            current().warning("actor merge reversal failed", actor_id=payload.actor_id, exc_info=True)
        return restored

    async def _relink_stranded(self, payload: ActorScrapePayload) -> None:
        """(fork) 以前撤过别名、靠它挂在她名下的片重新认人 (撤的当时没做的). 失败不挡刮削."""
        try:
            names = await self._repo.withdrawn_alias_names(payload.actor_id)
            for change in await self._repo.relink_films_of_withdrawn_aliases(payload.actor_id, names) if names else []:
                current().info("actor films relinked", actor_id=payload.actor_id, films=change.metadata_ids)
                await follow_nfo(
                    self._repo, change, sync_nfo=payload.sync_nfo, enabled=self._config.facet_dedup.sync_nfo
                )
        except Exception:
            current().warning("actor film relink failed", actor_id=payload.actor_id, exc_info=True)

    async def _split_mixed(self, payload: ActorScrapePayload) -> tuple[int | None, SplitPlan | None]:
        """(fork) 名下混了两个人 (两个官方女优编号) 的先拆开再刮; 返回 ``(新条目 id, 要记待审的计划)``. 失败不挡刮削."""
        try:
            plan = await self._repo.plan_actor_split(payload.actor_id)
            if plan.action == "review":
                return None, plan
            if plan.same_person:
                await self._repo.close_actor_split_review(payload.actor_id, plan.reason)
            if plan.action != "split":
                return None, None
            actor = await self._repo.get_actor(payload.actor_id)
            new_id = await self._repo.split_actor(payload.actor_id, plan)
            if new_id is None or actor is None:
                return None, None
            await self._repo.close_actor_split_review(payload.actor_id, "已按规则拆开")
            current().warning("actor split in two", new_actor_id=new_id, films=len(plan.move_films), why=plan.reason)
            await follow_nfo(
                self._repo,
                FacetChange(
                    renames=[FacetRename(kind=FacetKind.ACTOR, old=actor.name, new=plan.new_name)],
                    changes=[
                        MetadataFacetChange(metadata_id=i, before=[actor.name], after=[plan.new_name])
                        for i in plan.move_films
                    ],
                ),
                sync_nfo=payload.sync_nfo,
                enabled=self._config.facet_dedup.sync_nfo,
            )
            return new_id, None
        except Exception:
            current().warning("actor split failed", actor_id=payload.actor_id, exc_info=True)
            return None, None

    async def _reassign_alias_films(self, payload: ActorScrapePayload) -> None:
        """(fork) 只靠别名认错人的片改认给同名的另一位 (``aggregate/alias_scope.py``). 失败不挡刮削."""
        try:
            for holder_id in await self._repo.alias_holder_ids(payload.actor_id):
                holder = await self._repo.get_actor(holder_id)
                page = await stored_minnano_page(holder_id, holder.raw) if holder is not None else None
                if page is not None:  # 旧快照解析时没留别名适用范围: 用第一层原文补认
                    await self._repo.set_actor_alias_scopes(holder_id, minnano_alias_scopes(page))
            for plan in await self._repo.plan_alias_reassign(payload.actor_id):
                done = await self._repo.apply_alias_reassign(plan)
                if done is None:
                    continue
                target, moved = done
                current().warning(
                    "films reassigned from an alias holder",
                    holder_actor_id=plan.holder_id,
                    target_actor_id=target,
                    films=len(moved),
                )
                await follow_nfo(
                    self._repo,
                    FacetChange(
                        renames=[FacetRename(kind=FacetKind.ACTOR, old=plan.holder_name, new=plan.alias)],
                        changes=[
                            MetadataFacetChange(metadata_id=i, before=[plan.holder_name], after=[plan.alias])
                            for i in moved
                        ],
                    ),
                    sync_nfo=payload.sync_nfo,
                    enabled=self._config.facet_dedup.sync_nfo,
                )
        except Exception:
            current().warning("alias reassign failed", actor_id=payload.actor_id, exc_info=True)

    async def _recheck_offline(self, actor_id: int, reason: str, *, sync_nfo: bool = False) -> list[FollowupTask]:
        """用库里快照重核一位 (``sync_nfo`` 照原任务传: 重核里改名 / 合并也要同步 NFO); 重核时又并入了别人 (影片变了) 的再核, 最多 ``MAX_SELF_RECHECKS`` 次.
        返回各次重核排出的后续任务 (翻译 / 推送), 由调用方并进本次任务的返回值."""
        films = set(await self._repo.get_actor_film_numbers(actor_id))
        followups: list[FollowupTask] = []
        for _ in range(MAX_SELF_RECHECKS):
            current().info("actor rechecked offline", recheck_actor_id=actor_id, reason=reason)
            again = await self._scrape(
                ActorScrapePayload(actor_id=actor_id, offline=True, no_organize=True, sync_nfo=sync_nfo)
            )
            if not again.success:
                current().warning(
                    "actor offline recheck failed", recheck_actor_id=actor_id, reason=reason, error=again.error
                )
                break
            followups.extend(again.followups)
            now = set(await self._repo.get_actor_film_numbers(actor_id))
            if now == films or await self._repo.get_actor(actor_id) is None:
                break
            films, reason = now, "films merged"
        return followups

    async def _scrape(self, payload: ActorScrapePayload) -> TaskResult[ActorScrapeResult]:
        with cast_roster_scope(await self._cast_roster.keys()):  # (fork) 「・」连写拆不拆按库里已有演员定 (台账 Q213)
            return await self._scrape_inner(payload)

    async def _scrape_inner(self, payload: ActorScrapePayload) -> TaskResult[ActorScrapeResult]:
        bind_contextvars(actor_id=payload.actor_id)
        rec = current()

        # 校验 Actor 与站点资格.
        actor = await self._repo.get_actor(payload.actor_id)
        if actor is None:
            # 排队期间演员被合并或删除: 没有可刮的对象, 不算失败 (Q202).
            rec.info("actor gone before scrape, skipped", actor_id=payload.actor_id)
            return TaskResult(
                True,
                result=ActorScrapeResult(
                    actor_id=payload.actor_id,
                    field_sources={},
                    failed_sites=[],
                    image_count=0,
                    skipped=f"演员 {payload.actor_id} 已不存在 (排队期间被合并或删除)",
                ),
            )

        if is_placeholder(actor.name):
            # (Q236) 占位名 (``-`` / ``---`` / ``[[]]`` ...) 不是人, 没有页面可刮: 不发请求 (入队处已不排, 这里兜住手动 / 旧任务 / 别的入口)
            rec.info("actor name is a placeholder, skipped", actor_id=payload.actor_id, name=actor.name)
            return TaskResult(
                True,
                result=ActorScrapeResult(
                    actor_id=payload.actor_id,
                    field_sources={},
                    failed_sites=[],
                    image_count=0,
                    skipped=f"演员名「{actor.name}」是来源的占位符, 不是人, 不刮削",
                ),
            )

        names = await self._repo.get_actor_lookup_names(payload.actor_id)
        if not names:
            return TaskResult(success=False, error=f"演员 {payload.actor_id} 没有可用于查找的名字")

        bind_contextvars(actor_name=actor.name)
        cfg = self._config.actor_scraping
        all_profile_sites = [s for s in cfg.profile_sites if is_actor_profile_site(s)]
        all_image_sites = [s for s in cfg.image_sites if is_actor_image_site(s)]
        ignored = [
            *[s for s in cfg.profile_sites if not is_actor_profile_site(s)],
            *[s for s in cfg.image_sites if not is_actor_image_site(s)],
        ]
        if ignored:
            rec.warning("actor scrape ignored sites lacking capability", sites=list(ignored))
        configured = _unique_sites([*all_profile_sites, *all_image_sites])
        if not configured:
            return TaskResult(success=False, error="尚未配置演员刮削站点")

        rules = IdentityRules.from_config(self._config.actor_scraping)
        try:  # 展示名统一成官方现名 (有官方署名作品证据才改); 改了名后下面按新名继续
            if (
                await unify_official_name(
                    self._repo, payload.actor_id, sync_nfo=payload.sync_nfo, enabled=self._config.facet_dedup.sync_nfo
                )
                is not None
            ):
                actor = await self._repo.get_actor(payload.actor_id) or actor
            if (
                await drop_year_marker(  # (fork)
                    self._repo, payload.actor_id, sync_nfo=payload.sync_nfo, enabled=self._config.facet_dedup.sync_nfo
                )
                is not None
            ):
                actor = await self._repo.get_actor(payload.actor_id) or actor
        except Exception:
            rec.warning("actor official name unify failed", actor_id=payload.actor_id, exc_info=True)
        if is_anonymous_name(actor.name, rules):
            # 匿名占位名 (「N・Yさん」首字母加敬称) 不是可识别的名字: 不刮资料, 不参与合并; NFO 里仍按影片署名原样写出
            rec.info("actor name is anonymous, skipped", actor_id=payload.actor_id, name=actor.name)
            return TaskResult(
                True,
                result=ActorScrapeResult(
                    actor_id=payload.actor_id,
                    field_sources={},
                    failed_sites=[],
                    image_count=0,
                    skipped=f"演员名「{actor.name}」是匿名占位写法, 不是可识别的名字, 不刮削",
                ),
            )
        signals = (
            await self._repo.get_actor_gender_signals(payload.actor_id, rules)
            if actor.gender is not ActorGender.MALE
            else None
        )
        if signals is not None:
            # 只从「未知」自动判虚拟, 每次复查; 自动判过的在不再全是 AI 作品时回退成「未知」 (用户锁定 / 手工设的不动)
            gender_source = (actor.field_sources or {}).get(str(ActorField.GENDER))
            new_gender = decide_virtual_gender(
                gender=actor.gender,
                gender_source=gender_source,
                gender_locked=ActorField.GENDER in locked_fields_of(actor),
                signals=signals,
                min_keyword_films=rules.virtual_keyword_min_films,
            )
            if new_gender is not None:
                sources = dict(actor.field_sources or {})
                if new_gender is ActorGender.VIRTUAL:
                    sources[str(ActorField.GENDER)] = AUTO_VIRTUAL_SOURCE
                else:
                    sources.pop(str(ActorField.GENDER), None)
                await self._repo.update_actor(payload.actor_id, gender=new_gender, field_sources=sources)
                actor.gender = new_gender
                rec.info(
                    "actor virtual gender changed",
                    actor_id=payload.actor_id,
                    to=str(new_gender),
                    films=signals.films,
                    virtual=signals.virtual_films,
                )
        if actor.gender is ActorGender.VIRTUAL:
            # 虚拟人物 (AI 作品的人设) 没有真人资料: 不去资料站查, 免得把站点推断的真人资料补到人设上
            rec.info("actor is virtual, skipped", actor_id=payload.actor_id, name=actor.name)
            return TaskResult(
                True,
                result=ActorScrapeResult(
                    actor_id=payload.actor_id,
                    field_sources={},
                    failed_sites=[],
                    image_count=0,
                    skipped=f"演员「{actor.name}」是虚拟人物, 没有真人资料, 不刮削",
                ),
            )
        external_female: tuple[str, str] | None = None
        if signals is not None and actor.gender is ActorGender.UNKNOWN:
            verdict, basis, why = infer_gender(signals)
            if verdict is GenderVerdict.FEMALE:
                external_female = (basis, why)
                rec.info("actor gender inferred", actor_id=payload.actor_id, basis=basis, why=why)

        gender = actor.gender
        # 性别已知时按该性别裁站; unknown 时其余站暂缓, 第一段学到性别则按性别补查, 没学到则照常补查.
        sites, gated = filter_sites_for_gender(configured, gender)
        deferred = gated if gender is ActorGender.UNKNOWN else []

        # (fork, Q232) 点名站的任务 (``only_sites``: 补抓被推迟的站 / 站点失败重试) 只请求点名的站: 其余站只读库里的快照, 没有可用快照也不请求、不记失败
        # (同影片的 cache_only). (B3) 单看 ``only_sites`` 就收窄, 不再要求同时带 ``no_defer``; 被点名的站不受 javdb / 只填空按需开关约束.
        snapshot_only: list[SiteName] = []
        if payload.only_sites:
            requested = set(payload.only_sites)
            snapshot_only = [s for s in [*sites, *deferred] if str(s) not in requested]
            sites = [s for s in sites if str(s) in requested]
            deferred = [s for s in deferred if str(s) in requested]
        named_sites = bool(payload.only_sites)

        # (fork) javdb 按需: 先留着不请求 (``actor_javdb_gate``); 旧快照照常参与
        javdb_held = holds_javdb(
            cfg.javdb_mode, ask=payload.ask_javdb, no_defer=payload.no_defer or named_sites, sites=[*sites, *deferred]
        )
        if javdb_held:
            sites = [s for s in sites if s is not SiteName.JAVDB]
            deferred = [s for s in deferred if s is not SiteName.JAVDB]

        # (fork) 只填空来源按需 (avwiki_perfect 与 sougouwiki 同主机串行限速): 先留着, 其它站出结果后档案有空 / 取值矛盾才问 (``actor_fill_gate``)
        fill_held = held_fill_sites(
            cfg.fill_only_mode,
            ask=payload.ask_javdb,
            no_defer=payload.no_defer or named_sites,
            sites=[*sites, *deferred],
        )
        if fill_held and not [s for s in sites if s not in fill_held]:
            fill_held = []  # 站点里只剩只填空来源: 不留着, 否则没有可查的站
        fill_held_first = [s for s in sites if s in fill_held]
        fill_held_late = [s for s in deferred if s in fill_held]
        if fill_held:
            sites = [s for s in sites if s not in fill_held]
            deferred = [s for s in deferred if s not in fill_held]

        if payload.offline:
            # 离线重算身份: 只用库里已存的站点快照, 一个请求都不发 (没有快照的站不查)
            stored_sites = {str(site) for site, snap in (actor.raw or {}).items() if _actor_from_raw(snap) is not None}
            sites = [s for s in sites if str(s) in stored_sites]
            deferred = [s for s in deferred if str(s) in stored_sites]
            if not sites:
                return TaskResult(
                    True,
                    result=ActorScrapeResult(
                        actor_id=payload.actor_id,
                        field_sources={},
                        failed_sites=[],
                        image_count=0,
                        skipped="离线重算身份: 库里没有可用的站点快照",
                    ),
                )

        if not sites and not snapshot_only:
            return TaskResult(success=False, error=f"没有适用于性别「{enum_text(gender)}」的演员刮削站点")

        # (fork) 拆分时认定的混页: 库里不留, 本次取到的也不用 (不给名字与资料, 不当证据)
        mixed = await self._repo.mixed_actor_pages(payload.actor_id)
        if mixed:
            actor.raw = {
                s: v for s, v in (actor.raw or {}).items() if not (isinstance(v, dict) and is_mixed_page(mixed, s, v))
            }

        use_metadata_cache = CacheKind.metadata in payload.use_cache
        # CacheKind.trans 写入 payload 但不改变本任务行为; raw 快照只经已查站读取, 被裁站不消费.
        raw_cache = (
            dict(actor.raw or {}) if use_metadata_cache or payload.only_changed or payload.offline else {}
        )  # (fork) 核对模式也要读旧快照

        actor_raw = dict(actor.raw or {})  # (fork) 放一边时退回的旧快照 (不看 use_cache)
        # (fork) 已知的 minnano 演员页网址只在身份判定为 accepted 时用 (held / suspect / foreign 的页面可能是别人的)
        known_urls: dict[str, str] = {}
        if SiteName.MINNANO in sites and actor.id is not None:
            records = await self._repo.list_actor_identity_records(actor.id)
            if any(r.site == SiteName.MINNANO.value and r.status == "accepted" for r in records):
                url = known_minnano_url(actor_raw)
                if url is not None:
                    known_urls[SiteName.MINNANO.value] = url
        if payload.no_defer:  # (fork, Q230) 补抓任务带着放弃前已搜到的详情页网址: 直接取页, 不再搜索
            known_urls.update({site: url for site, url in payload.known_urls.items() if site in DEFERRABLE_SITES})
            if SiteName.JAVDB.value not in known_urls and actor.id is not None:
                # 兜底 (旧补抓任务没带网址): 库里已记着 javdb 演员页网址就直接取页. 只信身份判定通过 (accepted) 的快照 (同 minnano),
                # 冷却 / 待重取的快照不用, 网址必须是配置的 javdb 站点下的 /actors/ 页 (快照里的网址可能来自别的站或被改过).
                recorded_url = await self._recorded_javdb_url(actor.id, actor_raw)
                if recorded_url is not None:
                    known_urls[SiteName.JAVDB.value] = recorded_url
        rec.info(
            "actor scrape started",
            name=actor.name,
            gender=gender,
            lookup_names=names,
            sites=list(sites),
            deferred_sites=list(deferred),
            use_cache=sorted(payload.use_cache),
        )

        # 缓存模式下快照超过 ``cache_max_age_days`` 的站这次重新请求 (请求不到仍退回旧快照); 离线重算与核对模式不看它
        expired_sites: set[str] = set()
        if use_metadata_cache and not payload.only_changed and not payload.offline:
            expired_sites = await self._expired_snapshot_sites(actor, cfg.cache_max_age_days)
            if expired_sites:
                rec.info("actor snapshots older than cache limit, refetching", sites=sorted(expired_sites))
        results: dict[SiteName, ActorMetadata | None] = {}
        fill_only_sites: set[str] = set()  # (fork) 只填空来源 (crawler.fill_only)
        failed_sites: list[str] = []
        cache_hits: set[str] = set()
        stale_fallback: set[str] = set()
        deferred_by_queue: set[str] = set()  # (fork) 排队太久先放一边的站 (``actor_defer``)
        found_urls: dict[str, str] = {}  # (fork, Q230) 放弃前已搜到的详情页网址
        snapshot_used: list[SiteName] = []  # (fork, Q232) 补抓任务里按库里快照参与合并的站
        observations: list[SiteObservation] = []
        attempts: list[FetchAttempt] = []
        rec.update_summary(eligible_sites=list(sites), sites_queried=list(sites))
        # 缺必需设置的站 (theporndb 没 token 等): 不发请求, 不算失败, 也不进 sites_queried (Q203).
        not_configured: set[SiteName] = set()

        # 分母取上限: 暂缓的站只在学到性别时才查询, 落空时由其后步骤补满, 进度不回退.
        progress_total = len(sites) + len(deferred) + 2
        done = 0

        # (fork) 期限内答过「没有」的站不再请求 (``sources/actor_answers.py``); 手动重刮、核对模式、不用资料缓存时照常请求
        store = sources_runtime.get_store()
        answers: dict[str, ActorAnswer] = {}
        resume = TaskAnswers()
        if store is not None and actor.id is not None and not payload.offline:
            if use_metadata_cache and not payload.only_changed and not payload.recheck_misses:
                answers = (await load_actor_answers(store, [actor.id])).get(actor.id, {})
            # (fork) 重启打断后接着跑的任务 (任务号不变): 沿用它自己已写进第一层的结果
            task_id = get_task_id()
            task = await self._repo.get_task(task_id) if task_id is not None else None
            if task_id is not None and task is not None:
                since = task.created_at if task.created_at.tzinfo else task.created_at.replace(tzinfo=UTC)
                if payload.resume_since:  # 排队中并进过重问请求: 此前取到的不沿用
                    since = max(since, datetime.fromisoformat(payload.resume_since))
                resume = await answers_of_task(
                    store,
                    actor.id,
                    task_id,
                    since,
                    fresh_sites={*payload.refresh_sites, *payload.refetch_sites, *payload.reparse_sites},
                )
        ttl = miss_ttl(cfg.cache_max_age_days)

        async def _fetch_phase(phase: Sequence[SiteName]) -> None:
            nonlocal done
            crawlers = await self._factory.get_actor_crawlers(phase)
            reasons = {site: reason for site in phase if (reason := _not_configured(crawlers.get(site)))}
            if reasons:
                not_configured.update(reasons)
                rec.update_summary(sites_queried=[s for s in sites if s not in not_configured])
                rec.info("actor sites not configured, skipped", sites={str(k): v for k, v in reasons.items()})
                phase = [site for site in phase if site not in reasons]
                done += len(reasons)
            fill_only_sites.update(
                str(s) for s, c in crawlers.items() if getattr(c, "fill_only", False) is True
            )  # (fork)
            romaji = await self._romaji_names(names) if _any_needs_romaji(crawlers.values()) else []  # (fork)

            # (fork) 每站一个排队时间钟: 限速排队超过上限就先放一边 (``actor_defer``)
            clocks = {str(site): QueueClock() for site in phase}

            async def _one(site: SiteName) -> tuple[SiteName, ActorMetadata | None]:
                nonlocal done
                site_names = _names_for(crawlers.get(site), names, romaji)  # (fork)
                known_url = known_urls.get(str(site))  # (fork)
                resumed = _actor_from_raw(resume.snapshots.get(str(site)))  # (fork) 本任务打断前取到的
                remembered = resumed is None and (  # (fork)
                    str(site) in resume.misses
                    or (
                        str(site) not in actor_raw
                        and str(site) not in payload.refresh_sites
                        and still_missing(
                            answers.get(str(site)),
                            asked_keys(
                                str(site),
                                site_names,
                                known_site_ids.get() or {},
                                known_url,
                                current_person().birthday,
                            ),
                            now=datetime.now(UTC),
                            ttl=ttl,
                            site=str(site),
                        )
                    )
                )
                # (fork) 每站自己收第一层记录, 取完马上写: 任务中途被打断也不丢
                site_observations: list[SiteObservation] = []
                site_attempts: list[FetchAttempt] = []
                try:
                    meta, cache_hit = await _fetch_site(
                        site,
                        crawlers.get(site),
                        site_names,
                        raw_cache,
                        stale_fallback,
                        observations=site_observations,
                        attempts=site_attempts,
                        only_changed=payload.only_changed,  # (fork)
                        offline=payload.offline,
                        expired=str(site) in expired_sites,
                        legacy_raw=actor_raw,  # (fork)
                        known_url=known_url,  # (fork)
                        force_retry=(payload.no_defer and str(site) in DEFERRABLE_SITES)
                        or str(site) in payload.refresh_sites,  # (fork)
                        queue=QueueLimit(  # (fork)
                            clocks[str(site)],
                            cap_for(
                                str(site),
                                enabled=cfg.defer_slow_sites,
                                seconds=cfg.defer_max_wait_seconds,
                                retry=payload.no_defer
                                or named_sites,  # 点名站的任务 (失败重试) 本身就是为这个站来的: 不自己放弃再排一个
                            ),
                            deferred_by_queue,
                            found_urls,
                        ),
                        remembered=remembered,  # (fork)
                        resumed=resumed,  # (fork)
                        rejected=payload.rejected_pages.get(str(site), ()),  # (fork, Q315)
                    )
                finally:
                    if resumed is None:  # (fork) 沿用的快照已在第一层, 不重复写
                        # shield: 取消时这一站的写入不被打断
                        await asyncio.shield(self._record_sources(actor, site_observations, site_attempts))
                    observations.extend(site_observations)
                    attempts.extend(site_attempts)
                if cache_hit:
                    cache_hits.add(str(site))
                done += 1
                await self.report_progress(done, progress_total, f"{'cached' if cache_hit else 'fetched'} {site}")
                return site, meta

            # 并发完成, 结果按配置顺序收集: failed_sites 与合并优先级都不随完成顺序变化.
            gathered = await asyncio.gather(*(_one(site) for site in phase))
            for site, meta in gathered:
                if meta is not None and is_mixed_page(mixed, str(site), meta.model_dump()):
                    rec.info("actor page skipped: mixes two people", site=str(site), url=meta.source_url)
                    results[site] = None
                    continue
                results[site] = meta
                if meta is None:
                    failed_sites.append(site)

        # (fork, Q232) 补抓任务里没点名的站: 库里有可用快照就按快照参与合并 (原样不动, 连 ``_stale`` 标记都不改), 没有就当没这个站
        frozen_snapshot_sites = {str(s) for s in snapshot_only}
        for held_site in snapshot_only:
            raw_snapshot = actor_raw.get(held_site.value)
            kept_meta = _actor_from_raw(raw_snapshot) if raw_snapshot is not None else None
            if kept_meta is not None and retry_decision(raw_snapshot) not in ("skip", "refetch"):
                results[held_site] = kept_meta
                cache_hits.add(held_site.value)
                rec.note_cache_hit(str(held_site))
                snapshot_used.append(held_site)
        if snapshot_only:
            rec.info(
                "actor followup: only deferred sites requested",
                requested=[str(s) for s in sites],
                snapshot_only=[str(s) for s in snapshot_only],
                snapshot_used=[str(s) for s in snapshot_used],
            )
        if not payload.offline:
            # 作品表分页的站 (minnano / javdb) 为覆盖库里最早一部影片的日期多翻页 (最多 ``MAX_EXTRA_FILM_PAGES`` 页, 见 crawlers/actor/base.py)
            own_films = await self._repo.get_actor_film_refs(actor.id or payload.actor_id)
            film_window_start.set(own_films.dates[0] if own_films.dates else None)
        # (fork) 库里已知的编号交给按编号查人的站 (dmm、wikidata、tmdb). 不按站名挑: 漏了哪个站, 只点名它时就没有编号可查、一次都不请求
        if actor.id is not None:
            known_site_ids.set(known_ids_for(actor.provider_ids, {"dmm": await self._repo.get_actor_dmm_ids(actor.id)}))
        known_person.set(
            known_person_of(actor, names, locked=locked_fields_of(actor))
        )  # (fork) 按名字查人时排除同名的别人

        await _fetch_phase(sites)

        # 段间: 用第一段学到的性别重判暂缓站; 未取得性别则维持不查.
        second: list[SiteName] = []
        released_blind: set[SiteName] = set()
        learned = first_known_gender(results, profile_sites=all_profile_sites)
        if deferred:
            if learned is not None:
                second, _ = filter_sites_for_gender(deferred, learned)
            else:
                # 第一段没学到性别 (avbase 只认「男優」、javdb 被登录墙挡住时常见): 不能把「未知」当成「不是女优」,
                # 否则 minnano / sougouwiki / gfriends 永远查不到这个人 (台账 Q109). 查不到不算错.
                # 这样放行的站没有性别证据可依, 身份靠页面作品番号核对 (见下方 identity_unchecked).
                second = list(deferred)
                released_blind = set(second)
        if second:
            rec.info("actor scrape second phase", gender=learned, sites=list(second))
            rec.update_summary(eligible_sites=[*sites, *second])
            await _fetch_phase(second)

        if javdb_held:  # (fork) javdb 按需
            why = javdb_reason(results, ask=False, no_defer=False) if not payload.offline else None
            if why is not None:
                rec.info("actor javdb requested on demand", reason=why)
                rec.update_summary(javdb_reason=why)
                await _fetch_phase([SiteName.JAVDB])
                second = [*second, SiteName.JAVDB]
            else:
                legacy_javdb = _actor_from_raw(actor_raw.get(SiteName.JAVDB.value))
                if legacy_javdb is not None and retry_decision(actor_raw[SiteName.JAVDB.value]) not in (
                    "skip",
                    "refetch",
                ):
                    results[SiteName.JAVDB] = legacy_javdb
                    cache_hits.add(SiteName.JAVDB.value)
                    second = [*second, SiteName.JAVDB]  # 旧快照照常参与合并

        if fill_held:  # (fork) 只填空来源按需
            late_ok = (
                filter_sites_for_gender(fill_held_late, learned)[0] if learned is not None else list(fill_held_late)
            )
            candidates = [*fill_held_first, *late_ok]
            if learned is None:  # 性别没学到: 暂缓站按「盲放」处理, 身份靠作品核对, 与 always 模式一致
                released_blind |= set(late_ok)
            why_fill = fill_reason(
                results,
                {f: getattr(actor, f) for f in FILL_FIELDS},
                ask=payload.ask_javdb,
                no_defer=payload.no_defer,
            )
            if why_fill is not None and candidates and not payload.offline:
                rec.info(
                    "actor fill-only sites requested on demand", reason=why_fill, sites=[str(s) for s in candidates]
                )
                rec.update_summary(fill_only_reason=why_fill)
                await _fetch_phase(candidates)
                second = [*second, *candidates]
            else:
                for held in candidates:
                    legacy = _actor_from_raw(actor_raw.get(held.value))
                    if legacy is not None and retry_decision(actor_raw[held.value]) not in ("skip", "refetch"):
                        results[held] = legacy
                        cache_hits.add(held.value)
                        fill_only_sites.add(held.value)  # 旧快照也是只填空来源
                        second = [*second, held]  # 旧快照照常参与合并

        second = [*second, *snapshot_used]
        queried = {*sites, *second} - not_configured
        if not_configured or second:
            rec.update_summary(sites_queried=[s for s in [*sites, *second] if s in queried])
        # (fork) 点名的站全因来源暂停没请求成, 又没有别的事要做: 放回队列等暂停结束, 不按失败结束
        requested = {str(s) for s in queried} & {str(s) for s in payload.only_sites}
        if (
            requested
            and requested <= (_PAUSED_SITES.get() or set())
            and not (payload.reparse_sites or payload.refetch_sites or payload.recheck or payload.sync_nfo)
        ):
            rec.info("actor scrape postponed, source paused", sites=sorted(requested))
            return TaskResult(
                success=True,
                result=ActorScrapeResult(
                    actor_id=payload.actor_id,
                    field_sources={},
                    failed_sites=[],
                    image_count=0,
                    skipped="来源暂停中, 任务留在队列里",
                ),
                postpone=f"来源 {'、'.join(sorted(requested))} 暂停中, 恢复后再试",
            )
        if (
            payload.only_changed
            and not _changed_sites(results, cache_hits, stale_fallback)
            and not await self._has_unsettled_identity(actor)
            and not processed_before_latest_rule("actor", actor.last_scraped_at)  # (fork) 按旧规则算过的照常重算
        ):  # (fork)
            # 核对模式: 每个取到的站内容都与库里快照相同、上次处理也不早于最新的演员规则 (``lineage/rule_changes.py``),
            # 请求不到的站沿用库里旧快照. 不写演员、不排翻译 / 推送等后继.
            # 第一层的来源记录已逐站写过; 有身份未定的站时不提前返回, 走完整流程重新核对.
            await self._mark_refreshed(
                payload, actor.name, observations, attempts
            )  # (fork) 取到的 avbase 页与库里相同也算补过
            await note_first_fetches(self._repo, payload.actor_id, actor.raw, current().site_outcomes())  # (fork)
            await refund_unsent(self._repo, payload.actor_id, payload.only_sites, current().site_outcomes())  # (fork)
            rec.info("actor scrape unchanged", unchanged_sites=sorted(cache_hits), failed_sites=failed_sites)
            return TaskResult(
                success=True,
                result=ActorScrapeResult(
                    actor_id=payload.actor_id,
                    field_sources={},
                    failed_sites=failed_sites,
                    stale_fallback_sites=sorted(stale_fallback),
                    unchanged=True,
                    image_count=0,
                    outcomes=current().site_outcomes(),
                ),
            )
        profile_sites = [s for s in all_profile_sites if s in queried]
        image_sites = [s for s in all_image_sites if s in queried]

        if SiteName.MINNANO.value in cache_hits | stale_fallback:  # (fork) 旧快照没取过的经历从留存的演员页补
            await add_stored_minnano_overview(results, payload.actor_id, actor.raw)
        if SiteName.AVBASE.value in cache_hits | stale_fallback:  # (fork) 最新署名按留存的作品表用现行规则重算
            await refresh_stored_credit(results, payload.actor_id)
        # (fork) minnano 「別名」行里的作品名入库时空格已收掉: 用第一层留存的演员页原文重新认, 走缓存 / 退回旧快照的结果也剔掉
        minnano_titles = await stored_minnano_work_titles(payload.actor_id, actor.raw)
        if minnano_titles and (minnano_meta := results.get(SiteName.MINNANO)) is not None:
            results[SiteName.MINNANO] = minnano_meta.model_copy(
                update={"aliases": [a for a in minnano_meta.aliases if normalize_actor_name(a) not in minnano_titles]}
            )

        # 先核对每个站点的结果是不是这个人 (作品重合、独立来源计票), 通不过的整条不用.
        by_site: dict[str, ActorMetadata | None] = {str(site): meta for site, meta in results.items()}
        stored = _recorded_snapshots(actor.raw)
        records = await self._repo.list_actor_identity_records(payload.actor_id)
        decided = user_decided(
            {name: getattr(actor, name, None) for name in VOTE_FIELDS},
            actor.field_sources or {},
            (await self._repo.restored_actor_values(payload.actor_id)).fields,
        )
        decided = {  # (fork) 锁定的字段也是用户定的值
            **decided,
            **{str(f): getattr(actor, str(f)) for f in locked_fields_of(actor) if str(f) in VOTE_FIELDS},
        }
        verdicts = {row.site: PriorVerdict(row.status, row.evidence, row.snapshot_fetched_at) for row in records}
        adopted_sites = {
            row.site
            for row in records
            if (row.detail or {}).get("adopted") and _adoption_still_valid(row.detail, by_site.get(row.site), row.site)
        }  # 人工确认过是同一人的站 (页面内容变了的失效, 回到待审)
        placeholders = await load_placeholder_table(self._repo, self._config.actor_scraping)
        kept_birthday = kept_birthday_of(actor, by_site, placeholders)  # (fork) 库里留着的占位生日先降精度
        resolution = await self._resolve_identity(
            actor.id or payload.actor_id,
            actor.name,
            by_site,
            profile_sites,
            known_names=await self._known_names(actor, payload.actor_id, stored),
            blind_sites={str(site) for site in released_blind},
            library=with_kept_birthday(
                library_values(
                    {name: getattr(actor, name, None) for name in VOTE_FIELDS},
                    actor.field_sources or {},
                    locked=locked_fields_of(actor),
                ),
                kept_birthday,
            ),
            stored=with_kept_birthday(
                stored_values(
                    {name: getattr(actor, name, None) for name in SINGLE_SOURCE_REVIEW_FIELDS},
                    actor.field_sources or {},
                    locked=locked_fields_of(actor),
                ),
                kept_birthday,
            ),
            prior_anchors=prior_anchor_sites(
                stored,
                actor.name,
                verdicts,
                await self._prior_film_refs(actor.id or payload.actor_id, actor.name, stored, by_site, verdicts),
            ),
            placeholders=placeholders,
            rules=rules,
            external_female=external_female,
            adopted_sites=adopted_sites,
            decided=decided,
            filled={name: getattr(actor, name, None) for name in VOTE_FIELDS},
        )
        await self._honor_manual_reviews(payload.actor_id, resolution)
        await reject_borrowed_image(  # (fork) gfriends 给的文件名是另一位演员
            self._repo,
            actor,
            by_site.get(SiteName.GFRIENDS),
            resolution,
            kept_sites={*adopted_sites, *await self._repo.trusted_actor_sites(payload.actor_id)},
        )
        # (fork) 库内值对平票的保护 (Q207) 在 ``vote_fields(library=)`` 里按「库内一票」算 (只有多源核对或人工审定采用的值才算);
        # 单一来源改生日 (差一年以上) 由 ``vote_fields(stored=)`` 转人工审
        # 本次结果优先写回, 空位由库内值兜底.
        site_agg = merge_actor_checked(
            by_site,
            resolution,
            profile_sites=profile_sites,
            image_sites=image_sites,
            stored_bust=actor.bust,  # (fork)
        )
        if (
            resolution.female_evidence is not None
            and gender == ActorGender.UNKNOWN
            and site_agg.gender == ActorGender.UNKNOWN
        ):
            # 女优站命中且作品核对通过: 回填女性, 依据 (来源站) 记在 field_sources, 快照与番号留在 raw.
            site_agg.gender = ActorGender.FEMALE
            site_agg.field_sources["gender"] = gender_source_label(resolution.female_evidence)
            rec.info("actor gender set female", basis=resolution.female_evidence, why=resolution.gender_basis)
        if resolution.unchecked_sites or resolution.held:
            rec.update_summary(identity_unchecked_sites=sorted({*resolution.unchecked_sites, *resolution.held}))
        existing_aliases = await self._repo.get_actor_aliases(payload.actor_id)
        current_agg = actor_to_aggregated(actor).model_copy(update={"birthday": kept_birthday})
        fill_only_sites.update(resolution.fill_only_sites)  # (fork) 只凭生日认回来的旧名页面
        site_agg = apply_fill_only(  # (fork) 只填空来源不覆盖库内已有值
            site_agg,
            current_agg,
            kept={s: m for s, m in resolution.kept.items() if m is not None},
            fill_only_sites=fill_only_sites,
            existing_aliases=existing_aliases,
        )
        merged = merge_actor_scrape_result(site_agg, current_agg)
        tied_ids: set[str] = set()  # (fork) 不同来源组打平、不采用的编号键
        signed_ids = await self._repo.get_actor_dmm_ids(payload.actor_id)
        # (fork, Q529) 只记待审, 不换号
        fanza_doubt = await self._fanza_doubt(actor, by_site, resolution, existing_aliases, offline=payload.offline)
        merged = settle_provider_ids(
            merged, site_agg, current_agg, resolution.kept, tied_ids, signed_ids
        )  # (fork) 编号按来源组计票
        # AUTO 写入: 锁定字段保留库内值; 下载与任务结果同以过滤后集合为准, 不为注定丢弃的新图下载.
        merged = filter_locked_person_data(merged, locked=locked_fields_of(actor), current=actor_to_aggregated(actor))
        restored = await self._repo.restored_actor_values(payload.actor_id)
        if restored.manual_ids:  # (fork, 审查第 5 轮) 用户手填的编号优先于各站给的
            merged = merged.model_copy(update={"provider_ids": {**merged.provider_ids, **restored.manual_ids}})
        if merged.provider_ids:  # (fork) 外部编号全库唯一由写库前的 ``fix_profile`` 比作品证据定
            # (fork, 用户 12-21 第 2 轮) 同一外部页两人都照用着 (``SHARED_PAGE``): 这一页自己的人物编号谁都不新写 (交查重)
            shared_keys = {
                key
                for site, assessment in resolution.assessments.items()
                if assessment.detail.get(SHARED_PAGE) and (page := by_site.get(site)) is not None
                for key in own_page_ids(site, page)
            }
            if shared_keys:
                merged = merged.model_copy(
                    update={
                        "provider_ids": {
                            k: v
                            for k, v in merged.provider_ids.items()
                            if k not in shared_keys or (actor.provider_ids or {}).get(k) == v
                        }
                    }
                )
        blocked_aliases: list[str] = []
        if merged.aliases:  # (fork, 审计 P6) 别名写入前过滤: 与展示名同键 / 重复 / 另一位演员的展示名 / 含系列词的不写
            clean, blocked_aliases = await self._clean_aliases(actor, merged.aliases, rec, resolution)
            merged = merged.model_copy(update={"aliases": clean})

        choose = ActorField.IMAGE_URLS not in locked_fields_of(actor)  # (fork) 选头像: 锁定的不动
        if choose:
            merged = merged.model_copy(
                update={
                    "image_urls": await pick_avatars(
                        self._repo,
                        self._resource_store,
                        actor,
                        merged.image_urls,
                        aliases=existing_aliases,
                        pages={
                            SiteName(k): v
                            for k, v in {**resolution.kept, SiteName.GFRIENDS: by_site.get(SiteName.GFRIENDS)}.items()
                        },
                    )
                }
            )

        if cfg.download_images and merged.image_urls and self._web_client is not None and not payload.offline:
            policy = size_policy_from_config(self._config.scraping)
            image_origin: dict[str, str] = {}
            for site, found in by_site.items():
                for image_url in found.image_urls if found is not None else ():
                    image_origin.setdefault(image_url, site)
            with resource_context(
                subject_kind="actor",
                subject_key=str(actor.id) if actor.id is not None else actor.name,
                actor_id=actor.id,
                task_id=get_task_id(),
                sites=ResourceSites.build(extra=image_origin),
            ):
                landed = False
                # (fork) xslist 排在最后下: 先看别的站下到多大, 用得着才取 (要过盾)
                for url in sorted(merged.image_urls, key=is_xslist_image):
                    if is_xslist_image(url) and not await xslist_wanted(merged.image_urls, self._resource_store):
                        rec.info("actor image skipped: large enough avatar on hand", url=url)
                        continue
                    if landed and (is_minnano_thumbnail(url) or is_stashbox_image(url)):
                        # (fork) 前面已有图落盘: 125px 缩略图 (minnano 主机门每 6 秒一次) 与 stash-box 的图 (占查询额度) 留在候选里,
                        # 界面要用时经图片代理按需下载
                        rec.info("actor image skipped: slow image host (earlier image landed)", url=url)
                        continue
                    with retry_scope(CacheKind.metadata not in payload.use_cache):  # (fork)
                        got = await self._resource_store.acquire(
                            url, self._web_client, kind="actor", size_policy=policy
                        )
                    # (fork) 下到的是横图 / 太小的不算: 接着下后面的候选
                    landed = landed or (got is not None and not bad_avatar(probe_oriented_size(got)))
            if choose:  # (fork) 下完才量得出尺寸: 再排一次
                merged = merged.model_copy(
                    update={"image_urls": await order_avatars(merged.image_urls, self._resource_store)}
                )
        if choose:  # (fork) 用不着的 xslist 网址不留在候选里
            pruned = await prune_xslist(merged.image_urls, self._resource_store)
            merged = merged.model_copy(update={"image_urls": pruned})
        await self.report_progress(progress_total - 1, progress_total, "images")

        # 本次没真正取到的站, 库里的旧快照保留 (数据三层: 外部原始数据): 缓存命中的原样不动 (含 _ 开头的内部键,
        # 聚合里 model_dump 过的副本会抹掉它们), 其余标 _stale (失败写原因; 没查 / 被性别裁掉的写 not_fetched).
        stamp = datetime.now(UTC)
        old_raw = dict(actor.raw or {})
        marks = stale_marks(failed_sites, current().site_outcomes(), fallback_sites=stale_fallback, at=stamp)
        reused = cache_hits | stale_fallback
        fresh = {str(site) for site, meta in results.items() if meta is not None} - reused
        merged.raw = merge_raw_keep_stale(
            old_raw,
            {site: snap for site, snap in merged.raw.items() if site in fresh or site in reused or site not in old_raw},
            StalePlan(
                at=stamp.isoformat(),
                marks=marks,
                untouched_sites=cache_hits,
                retained_sites=stale_fallback,
                # 没设置的站这次没发请求: 旧快照原样保留, 不每次都标一遍「没取到」.
                frozen_sites={str(site) for site in not_configured} | frozen_snapshot_sites,
            ),
        )
        stale_now = stale_sites(merged.raw, stamp.isoformat())
        keep_image_sites: set[str] = set()
        merged = await fix_profile(  # (fork)
            self._repo,
            actor,
            merged,
            resolution,
            by_site,
            restored,
            fill_only=fill_only_sites,
            keep_image_sites=keep_image_sites,
            tied_ids=tied_ids,
        )
        old_tagline = actor.tagline  # (fork)
        apply_aggregated_to_actor(actor, merged)
        # 别名行整表替换为「既有行 + 站点名」并集 (去重/去展示名/锁判定在行写入层).
        # (fork) 库里已有的、来源抓来的别名行重新过一遍格式校验: 存量脏别名靠这次 (走缓存的) 重跑清掉; 删掉 / 改写的在同一个写事务里
        # 移进 actor_corrections (可按批次还原), 见 ``handlers/actor_alias_clean.py``. 别名已锁时写入层不动别名行, 这里也不清.
        cleaned_aliases: list[AliasDrop] = []
        alias_batch: str | None = None
        if ActorField.ALIASES in locked_fields_of(actor):
            saved = await self._repo.save_actor(actor, aliases=[*existing_aliases, *merged.aliases])
        else:
            if minnano_titles is None and SiteName.MINNANO.value in fresh:
                # 这次才真取到 minnano 演员页 (此前的快照没留原页): 上面已写进第一层, 现在就能认
                minnano_titles = await stored_minnano_work_titles(payload.actor_id, actor.raw)
            rebase = AliasRebase(
                payload.actor_id,
                raw=old_raw,
                work_titles={SiteName.MINNANO.value: minnano_titles} if minnano_titles else None,
                reverted=restored.aliases,
            )
            batch = new_batch_id(payload.actor_id)
            saved, corrected = await self._repo.save_actor_rebasing_aliases(
                actor,
                site_aliases=merged.aliases,
                rebase=rebase,
                batch_id=batch,
                applied_by=ALIAS_CLEAN_APPLIED_BY,
                record_aliases=True,  # (fork) 还有没放回的「是同一人」确认时记进修改记录, 撤销确认时一起退回
            )
            cleaned_aliases = rebase.log(corrected, batch)
            alias_batch = batch if cleaned_aliases else None
        if saved is None:
            return TaskResult(
                success=False,
                error=f"保存演员 {payload.actor_id} 失败",
                result=ActorScrapeResult(
                    actor_id=payload.actor_id,
                    field_sources=dict(merged.field_sources),
                    failed_sites=failed_sites,
                    image_count=len(merged.image_urls),
                    outcomes=current().site_outcomes(),
                ),
            )
        if old_tagline and saved.tagline != old_tagline and not_intro_tagline(old_tagline):  # (fork)
            await self._repo.drop_unused_tagline_translation(old_tagline)  # 清掉的旧值: 它的译文记录不留
        # (fork) avbase 署名补齐: 这次真请求了 avbase 并得到确定的结果才记该演员已补; 请求不到的下次启动再排
        await self._mark_refreshed(payload, actor.name, observations, attempts)
        await note_first_fetches(self._repo, payload.actor_id, saved.raw, current().site_outcomes())  # (fork)
        await refund_unsent(self._repo, payload.actor_id, payload.only_sites, current().site_outcomes())  # (fork)
        # 各站已查、来源没有资料: 没有失败 / 退回旧快照的站, 有站点身份核对通过, 头像、生日、简介仍空 -> 记时间 (离线重算同条件, 不联网)
        exhausted = (
            not failed_sites
            and not stale_fallback
            and any(status is SiteStatus.ACCEPTED for status in resolution.status.values())
            and not saved.image_urls
            and not saved.birthday
            and not (saved.overview or "").strip()
        )
        # (B14) 离线重算没有联网查过: 只能清掉「已查、没有资料」(比如已经有了资料), 不能新写; 新写只能在真正联网查过之后.
        if not (exhausted and payload.offline):
            await self._repo.set_actor_data_exhausted(payload.actor_id, exhausted)
        await self._save_field_reviews(
            payload.actor_id,
            actor,
            resolution,
            {site: meta.fetched_at for site, meta in by_site.items() if meta},
            [fanza_doubt] if fanza_doubt is not None else [],
        )
        withdrawn = WithdrawOutcome(WithdrawPlan())
        final_overview = saved.overview
        blocked_aliases, likely_same = await self._keep_confirmed_aliases(saved, blocked_aliases, resolution, by_site)
        if cfg.withdraw_untrusted:  # (fork) 不可信站点此前写进库里的别名与字段回撤 (可经 actor_corrections 还原)
            withdrawn = await withdraw_untrusted(
                self._repo,
                saved,
                untrusted=untrusted_sites_of(
                    resolution, verdicts, user_trusted=await self._repo.trusted_actor_sites(payload.actor_id)
                ),
                snapshots={**stored, **{site: meta for site, meta in by_site.items() if meta is not None}},
                kept=resolution.kept,
                unproven=resolution.lacking_sites,
                keep_id_sites={  # 待审没有反证、库里网址照留的站: 编号跟网址走
                    s for s in resolution.held if s in (saved.source_urls or {}) and not page_disproved(resolution, s)
                },
                keep_image_sites=keep_image_sites,
                order=[str(s) for s in profile_sites],
                blocked_aliases=[*blocked_aliases, *resolution.predebut_names, *resolution.borrowed_names],
            )
            for change in withdrawn.relinked:  # (fork) 改挂的片, NFO 跟改
                await follow_nfo(
                    self._repo, change, sync_nfo=payload.sync_nfo, enabled=self._config.facet_dedup.sync_nfo
                )
            if withdrawn.plan:
                rec.update_summary(
                    withdrawn_aliases=[a.name for a in withdrawn.plan.aliases],
                    withdrawn_fields=[f.field for f in withdrawn.plan.fields],
                    withdrawn_provider_ids=[p.key for p in withdrawn.plan.provider_ids],  # (fork)
                    withdraw_batch=withdrawn.batch_id,
                )
                if any(f.field == "overview" for f in withdrawn.plan.fields):
                    # 后续 (翻译、推送) 用撤回之后的简介, 不是撤回之前存下的那份
                    after = await self._repo.get_actor(payload.actor_id)
                    final_overview = after.overview if after is not None else None
        if await withdraw_emptied_overview(self._repo, saved, by_site):  # (fork)
            final_overview = None
        await self._decline_borrowed(payload.actor_id, resolution)  # (fork) 要在「失去依据撤回」之前
        await reopen_page_only_declines(self._repo, payload.actor_id)  # (fork) 只凭各立一页记的「不是同一人」撤回
        gone = [*(a.name for a in withdrawn.plan.aliases), *(d.alias for d in cleaned_aliases)]
        if unlinked := await self._repo.withdraw_unlinked_actor_pending(payload.actor_id, gone):
            rec.info("actor pending pairs lost their link", actor_id=payload.actor_id, withdrawn=unlinked)
        await self._propose_same_person(saved, resolution)
        pushed_actor_id, shared_alias_skipped = await self._apply_stage_name(
            payload.actor_id, resolution.kept.get(SiteName.SOUGOUWIKI), sync_nfo=payload.sync_nfo
        )
        await record_name_overlap(self._repo, pushed_actor_id, resolution.kept.get(SiteName.SOUGOUWIKI))  # (fork)
        await self._propose_cast_name_merges(
            actor, resolution, by_site
        )  # 放在改名 / 现名待审之后: 同一对名字已有待审时不再重复提
        await self._propose_listed_pairs(pushed_actor_id, likely_same)  # 同上: 艺名那一步能直接合并的先合并
        # (fork) 放最后: 同一对名字已有待审时不再重复提; 证据够的直接合并, 之后用合并后还在的那个 id
        pushed_actor_id = await self._propose_cast_namesakes(pushed_actor_id, sync_nfo=payload.sync_nfo)
        await self.report_progress(progress_total, progress_total, "saved")

        rec.info(
            "actor scrape completed",
            field_sources=merged.field_sources,
            failed_sites=failed_sites,
            not_queried_sites=[s for s in configured if s not in queried and s not in not_configured],
            not_configured_sites=sorted(not_configured),
            image_count=len(merged.image_urls),
        )
        await queue_performer_flag_recompute(self._repo, self._config, actor_id=pushed_actor_id)  # (fork)
        learned_names: set[str] = set()  # (fork, Q315) 本次新学到的查找名
        if pushed_actor_id == payload.actor_id and not payload.offline:
            learned_names = set(await self._repo.get_actor_lookup_names(payload.actor_id)) - set(names)
        missed_sites = {a.key for a in attempts if a.outcome == "miss"} | {
            str(row.site) for row in current().site_outcomes() if row.detail == REMEMBERED_MISS
        }
        rejected_now: dict[str, str] = {}  # (fork, Q315) 这次取到、判成另一个人的页面: 换名字再查
        if (
            pushed_actor_id == payload.actor_id
            and not payload.offline
            and len(await self._repo.get_actor_lookup_names(payload.actor_id)) > 1
        ):
            foreign = {
                r.site for r in await self._repo.list_actor_identity_records(payload.actor_id) if r.status == "foreign"
            }
            rejected_now = {
                o.key: o.detail_url
                for o in observations
                if o.key in foreign and o.detail_url and o.detail_url not in payload.rejected_pages.get(o.key, [])
            }
        return TaskResult(
            success=True,
            retry=site_failures.actor_retry(payload, current().site_outcomes()),  # (fork)
            result=ActorScrapeResult(
                actor_id=payload.actor_id,
                field_sources=dict(merged.field_sources),
                failed_sites=failed_sites,
                stale_sites=stale_now,
                stale_fallback_sites=sorted(stale_fallback),
                image_count=len(merged.image_urls),
                outcomes=current().site_outcomes(),
                shared_alias_skipped=shared_alias_skipped,
                withdraw_batch_id=withdrawn.batch_id,  # (fork)
                withdrawn_aliases=len(withdrawn.plan.aliases),
                withdrawn_fields=len(withdrawn.plan.fields),
                withdrawn_provider_ids=len(withdrawn.plan.provider_ids),
                alias_clean_batch_id=alias_batch,  # (fork)
                cleaned_aliases=len(cleaned_aliases),
            ),
            followups=[
                *await self._followups(pushed_actor_id, final_overview),
                # (fork) 排队太久先放一边的站 (库里旧快照照常退回): 补抓一次, 补抓任务对它不看失败冷却, 真的去刷新
                # (fork) 这位被并进另一位时, 搜到的网址是并掉那个名字的页面, 不带给补抓
                *deferred_followups(
                    pushed_actor_id,
                    sorted(deferred_by_queue),
                    found_urls if pushed_actor_id == payload.actor_id else None,
                ),
                *alias_followups(  # (fork, Q315)
                    pushed_actor_id, missed_sites, learned_names, rejected_now, payload.rejected_pages
                ),
            ],
        )

    async def _has_unsettled_identity(self, actor: Actor) -> bool:
        """(fork) 库里还有身份没定的站: ``raw`` 里带 ``identity_unchecked`` 的快照, 或身份记录为 held / suspect / unchecked.

        这类站的结果要靠完整流程重新核对, 月度核对 (``only_changed``) 不能因为「内容没变」就跳过.
        """
        for snapshot in (actor.raw or {}).values():
            if isinstance(snapshot, dict) and snapshot.get("identity_unchecked") is True:
                return True
        unsettled = {SiteStatus.HELD, SiteStatus.SUSPECT, SiteStatus.UNCHECKED}
        records = await self._repo.list_actor_identity_records(actor.id)
        return any(row.status in unsettled for row in records)

    async def _mark_refreshed(
        self,
        payload: ActorScrapePayload,
        name: str,
        observations: Sequence[SiteObservation],
        attempts: Sequence[FetchAttempt],
    ) -> None:
        """(fork) avbase 署名补齐、改名后重取与原页补存 (``refresh_sites`` 点了该站) 的完成标记: 这次真请求了该站并得到确定的结果
        (``refresh_settled``) 才记, 下次启动不再排这位演员; 请求失败 / 被放一边 / 只用了缓存的不记. ``name``: 请求时的展示名."""
        marks: list[str] = []
        if refresh_settled(SiteName.AVBASE, payload.refresh_sites, observations, attempts):
            marks += [avbase_credit_mark(payload.actor_id), avbase_renamed_mark(payload.actor_id, name)]
            marks.append(page_mark(SiteName.AVBASE, payload.actor_id))
        if refresh_settled(SiteName.MINNANO, payload.refresh_sites, observations, attempts):
            marks.append(page_mark(SiteName.MINNANO, payload.actor_id))
        for mark in marks:
            await self._repo.record_site_backfill(mark, origin="backfill", actors=1, now=datetime.now(UTC))

    @staticmethod
    async def _record_sources(actor: Actor, observations: list[SiteObservation], attempts: list[FetchAttempt]) -> None:
        """第一层: 本次演员刮削真请求到的站点快照与失败尝试 (``subject_kind=actor``). 缓存复用的站不记; 写失败只记 error."""
        store = sources_runtime.get_store()
        if store is None or not (observations or attempts):
            return
        # 对象键用 actor_id (字符串): 改名、合并后取代链不断; 取不到 actor_id 才退回展示名, 并在 note 里写明
        subject_key, note = (
            (str(actor.id), None) if actor.id is not None else (actor.name, "无 actor_id, 对象键退回展示名")
        )
        await store.record_observations(
            subject_kind="actor",
            subject_key=subject_key,
            observations=observations,
            attempts=attempts,
            actor_id=actor.id,
            task_id=get_task_id(),
            note=note,
        )

    async def _page_entities(
        self, meta: ActorMetadata, present: Sequence[ActorMetadata], display_name: str, costars: Mapping[int, set[str]]
    ) -> set[int]:
        """库里「页面那位」的实体 (``entity_ids_named``). (fork, 用户 12-21 第 2 轮) 她的同片演员还按各自快照里的名字认 (通用名不算):
        只看库里别名的话, 对方这一遍写进新别名就改变这里的排除, 结果随处理顺序变. 页面主名就是她展示名的不看同片的快照:
        对方快照里存着列了两人的同一页时, 会把她自己的页面当成对方的."""
        own_key = identity_key(display_name)
        mains = {meta.name, meta.current_name}
        names = [
            n for n in page_entity_names(meta, present) if n in mains or not (is_generic_name(n) or is_weak_name(n))
        ]  # (fork) 通用名、短名别名多人共用, 认不出是谁
        found = await self._stage_names.entity_ids_named(names)
        if own_key and own_key in {identity_key(n) for n in mains if n}:
            return found  # (fork) 页面主名 / 现名就是她: 不再看同片演员的快照
        keys = {key for name in names if not is_generic_name(name) and (key := identity_key(name))} - {own_key}
        return found | {other for other, own in costars.items() if own & keys}

    async def _prior_film_refs(
        self,
        actor_id: int,
        display_name: str,
        stored: Mapping[str, ActorMetadata],
        results: Mapping[str, ActorMetadata | None],
        verdicts: Mapping[str, PriorVerdict],
    ) -> dict[str, FilmRefs]:
        """本次不在场、但存着带作品列表快照的站: 按当前库里影片给出比对依据, 供 ``prior_anchor_sites`` 重算作品证据.
        没有资格当锚的快照 (没有判定记录、未采用等, 见 ``prior_anchor_eligible``) 不查库."""
        refs: dict[str, FilmRefs] = {}
        present = [meta for meta in results.values() if meta is not None]
        costars = await self._repo.get_costar_name_keys(actor_id)
        for site, meta in stored.items():
            if results.get(site) is not None or not (meta.film_numbers or meta.film_titles):
                continue
            if not prior_anchor_eligible(meta, verdicts.get(site)):
                continue
            others = await self._page_entities(meta, present, display_name, costars)
            refs[site] = await self._repo.get_actor_film_refs(actor_id, [*others])
        return refs

    async def _mark_costar_overlaps(
        self,
        actor_id: int,
        display_name: str,
        results: Mapping[str, ActorMetadata | None],
        refs: dict[str, FilmRefs],
    ) -> None:
        """(fork, 用户 12-21 第 2 轮) 页面主名不是她已证实的名字 (展示名、库里影片名单里只剩她一格的署名) 时, 标出她的多人影片里不能证明身份的
        (``FilmRefs.unproven``, 判法见 ``aggregate/actor_identity.unproven_films``): 共演造成的巧合重合不算作品证据."""
        pending = {site: meta for site, meta in results.items() if meta is not None and meta.name and meta.film_numbers}
        if not pending:
            return
        verified = {key for key in (identity_key(display_name),) if key}
        verified |= {key for site_refs in refs.values() for key, _ in site_refs.cast_hits}
        if all(identity_key(n) in verified for meta in pending.values() for n in (meta.name, meta.current_name) if n):
            return
        casts = await self._repo.get_actor_film_casts(actor_id)
        if not casts:
            return
        for site, meta in pending.items():
            if any(identity_key(n) in verified for n in (meta.name, meta.current_name) if n):
                continue
            unproven = unproven_films(casts, meta.name or "", verified)
            if unproven and site in refs:
                refs[site] = replace(refs[site], unproven=unproven)

    async def _propose_same_person(self, actor: Actor, resolution: Resolution) -> None:
        """(fork, 用户 12-21 第 2 轮) 同一外部页库里另一位也有快照, 页面名字同时列着两人的展示名 (``Resolution.same_person_claims``): 记「可能同一人」待审."""
        for site, claim in resolution.same_person_claims:
            if not claim.name or claim.actor_id == actor.id:
                continue
            draft = FacetGroupDraft(
                kind=FacetKind.ACTOR,
                names=[actor.name, claim.name],
                suggested_canonical=actor.name,
                reason=f"{site} 的同一个人物页同时列着「{actor.name}」与「{claim.name}」两人的展示名, 两人都有这一页的快照: 疑似同一人, 需要人工确认",
                source=FacetDedupSource.SITE_ID,
            )
            if await self._stage_names.settled_names(draft.names) is not None:
                continue
            if await self._repo.add_pending_facet_dedup(draft) is not None:
                current().info(
                    "actor shared-page merge proposed", actor_id=actor.id, other_id=claim.actor_id, site=site
                )

    async def _live_claim(self, site: str, claim: PageClaim) -> PageClaim | None:
        """(fork, 用户 12-21 第 2 轮) 对方对这一页有没有作品证据, 按对方的快照与影片当场核对 (不看对方上次的判定: 那随处理顺序变).
        作品比对就判定不是对方的 (``FOREIGN``), 对方不算认领, 返回 ``None``; 对方没有这个站的快照时沿用记录里的判定."""
        other = await self._repo.get_actor(claim.actor_id)
        snapshot = (other.raw or {}).get(site) if other is not None else None
        if not isinstance(snapshot, Mapping):
            return claim
        try:
            meta = ActorMetadata.model_validate(snapshot)
        except ValueError:
            return claim
        other_refs = await self._repo.get_actor_film_refs(claim.actor_id)
        evidence = assess_film_overlap(meta, other_refs).evidence
        if evidence is Evidence.FOREIGN:
            return None
        aliases = await self._repo.get_actor_aliases(claim.actor_id)
        return replace(
            claim, confirmed=evidence is Evidence.CONFIRMED, profile_match=_same_profile(meta, other, aliases)
        )

    async def _known_names(
        self, actor: Actor, actor_id: int, stored: Mapping[str, ActorMetadata]
    ) -> dict[str, frozenset[str]]:
        """(fork) 身份判定用的已有别名及其出处. 只有旧 NFO 写过的别名不算 (清单 A-16); 别名字段锁着的 (用户手改过) 全算."""
        aliases = await self._repo.get_actor_aliases(actor_id)
        origins = known_name_origins(aliases, stored)
        unlisted = [name for name, origin in origins.items() if not origin]
        if not unlisted or ActorField.ALIASES in locked_fields_of(actor):
            return origins
        nfo_only = await self._repo.get_actor_nfo_only_names(actor_id, unlisted)
        return known_name_origins(aliases, stored, nfo_only=nfo_only)

    async def _resolve_identity(
        self,
        actor_id: int,
        display_name: str,
        results: dict[str, ActorMetadata | None],
        profile_sites: Sequence[SiteName],
        known_names: Mapping[str, frozenset[str]] | None = None,
        blind_sites: Collection[str] = (),
        prior_anchors: Collection[str] = (),
        library: Mapping[str, LibraryValue] | None = None,
        stored: Mapping[str, LibraryValue] | None = None,
        placeholders: PlaceholderTable | None = None,
        rules: IdentityRules | None = None,
        external_female: tuple[str, str] | None = None,
        adopted_sites: Collection[str] = (),
        decided: Collection[str] = (),
        filled: Mapping[str, object] | None = None,
    ) -> Resolution:
        """每个带作品列表的站点结果与库里该演员的影片比对 (页面上别的人的共演作品不算); 规则见 ``aggregate/actor_identity.py``."""
        rec = current()
        refs: dict[str, FilmRefs] = {}
        present = [meta for meta in results.values() if meta is not None]
        by_others: dict[frozenset[int], FilmRefs] = {}
        costars = await self._repo.get_costar_name_keys(actor_id)
        dmm_ids = frozenset((await self._repo.get_actor_site_ids(actor_id)).get("dmm", ()))
        for site, meta in results.items():
            if meta is None:
                continue
            # 页面没有作品表的站也要查: 影片侧证据 (库里影片的网上出演名单写着页面上的名字) 不需要页面列出作品
            others = frozenset(await self._page_entities(meta, present, display_name, costars))
            if others not in by_others:
                by_others[others] = replace(await self._repo.get_actor_film_refs(actor_id, [*others]), dmm_ids=dmm_ids)
            refs[site] = by_others[others]
            if meta.film_numbers:  # (fork, 用户 12-21) 页面作品里库里有完整官方名单的影片: 官方列的是别的演员的算冲突片 (零重合按冲突比例判, 不按部数)
                checkable, conflicts = await self._repo.page_official_conflicts(
                    actor_id,
                    meta.film_numbers,
                    [n for n in (meta.name, meta.current_name, *meta.aliases) if n],
                    library_aliases=False,  # (fork, 第 2 轮) 她的名字只认展示名与页面名字: 库里别名随每遍重算变
                )
                refs[site] = replace(refs[site], official_checkable=checkable, official_conflicts=conflicts)
        await self._mark_costar_overlaps(actor_id, display_name, results, refs)
        two_people = await pages_of_two_people(  # (fork)
            self._repo, self._stage_names, actor_id, display_name, results, refs
        )
        # (fork) 同一外部页库里另一位也采用着时互斥 (``actor_identity._apply_page_claims``); 用户认定可信的站不查
        page_ids = {
            site: ids for site, meta in results.items() if meta is not None and (ids := own_page_ids(site, meta))
        }
        trusted = await self._repo.trusted_actor_sites(actor_id)
        claims = await self._repo.find_page_claims(
            actor_id, {site: ids for site, ids in page_ids.items() if site not in trusted}
        )
        claims = {
            site: [live for claim in found if (live := await self._live_claim(site, claim)) is not None]
            for site, found in claims.items()
        }
        if claims and (subject := await self._repo.get_actor(actor_id)) is not None:  # (fork) 合并审核未结的共有页
            for site, found in claims.items():
                if (meta := results.get(site)) is not None:
                    claims[site] = [
                        replace(c, blocks=await blocked_by_rival(self._repo, subject, c.actor_id, site, meta))
                        for c in found
                    ]
        cast_pages: dict[str, tuple[str, list[str]]] = {}
        verified_works: set[str] = set()
        for site, meta in results.items():
            if meta is None:
                continue
            detail = assess_film_overlap(meta, refs[site], rules).detail
            if detail.get("matched_numbers"):
                verified_works.add(site)
            numbers, name = detail.get("cast_matched_numbers"), detail.get("cast_name")
            if (
                isinstance(numbers, list)
                and isinstance(name, str)
                and site not in trusted
                and site not in adopted_sites
            ):
                cast_pages[site] = (name, [str(n) for n in numbers])
        borrowed = await borrowed_pages(  # (fork)
            self._repo, actor_id, display_name, cast_pages, results, verified_works
        )
        resolve = partial(
            resolve_site_results,
            results,
            refs,
            display_name=display_name,
            order=profile_sites,
            known_names=known_names,
            blind_sites=blind_sites,
            prior_anchors=prior_anchors,
            library=library,
            stored=stored,
            tiers=self._config.actor_scraping.birthday_source_tiers,
            placeholders=placeholders,
            height_gap=self._config.actor_scraping.height_review_gap_cm,
            rules=rules,
            external_female=external_female,
            adopted_sites=adopted_sites,
            page_claims=claims,
            decided=decided,
            page_ids=page_ids,
            two_people=two_people,
            borrowed=borrowed,
            filled=filled,
        )
        resolution = resolve()
        chained = [site for site, a in resolution.assessments.items() if a.detail.get("chain") == "films"]
        if chained:  # (fork) 经作品表认人时合集不计数: 只在用到时查一次
            numbers = {fold_number(n) for site in chained if (m := results.get(site)) for n in m.film_numbers if n}
            if compilations := await self._repo.films_listed_by_many(numbers, actors=COMPILATION_ACTORS):
                resolve = partial(resolve, compilations=compilations)
                resolution = resolve()
        # (fork) 第二遍: 没采用的页给的 FANZA 编号就是她的 (含 r18dev 以展示名署名的) 时, 按编号一致再判一次
        signed = await self._repo.get_actor_dmm_ids(actor_id)
        if rescued := _rescued_by_dmm_id(results, resolution, signed):
            for site in rescued:
                refs[site] = replace(refs[site], dmm_ids=signed)
                borrowed.pop(site, None)
            resolution = resolve()
        for site, (raw_value, reduced) in resolution.birthday_demoted.items():
            rec.info("actor birthday placeholder demoted", site=site, actor_id=actor_id, raw=raw_value, kept=reduced)
        for site, status in resolution.status.items():
            if status is not SiteStatus.ACCEPTED:
                rec.info(
                    "actor site result dropped",
                    site=site,
                    actor_id=actor_id,
                    status=status.value,
                    reason=resolution.reasons.get(site, ""),
                )
        for vote in resolution.conflicts:
            rec.warning(
                "actor field conflict kept", actor_id=actor_id, field=vote.field, candidates=dict(vote.candidates)
            )
        return resolution

    async def _honor_manual_reviews(self, actor_id: int, resolution: Resolution) -> None:
        """用户已人工结案 (如「保留库里现值」) 且候选没变的字段, 平票按来源顺序取的胜者不再覆盖库值.

        把该票改回「冲突」: 合并时该字段留空由库内值兜底; 随后记待审时指纹相同, 已结案的行不重开."""
        ties = {name: vote for name, vote in resolution.votes.items() if vote.tiebreak or vote.settled}  # (fork)
        if not ties:
            return
        rows = await self._repo.list_actor_field_reviews(actor_id=actor_id, status=ActorFieldReviewStatus.RESOLVED)
        for row in rows:
            vote = ties.get(row.field)
            if vote is None or not is_manual_resolution(row.resolution):
                continue
            draft = ActorFieldReviewDraft(
                field=vote.field,
                kind=ActorFieldReviewKind.CONFLICT,
                candidates={value: [str(s) for s in sites] for value, sites in vote.candidates.items()},
                kept_value=None,
                reason="",
            )
            if row.fingerprint in ("", draft_fingerprint(draft)):
                resolution.votes[vote.field] = FieldVote(vote.field, None, True, vote.candidates)
                current().info("actor tiebreak skipped: user resolved", actor_id=actor_id, field=vote.field)

    async def _still_opposed(
        self, actor_id: int, actor: Actor, resolution: Resolution, drafted: Collection[str]
    ) -> list[ActorFieldReviewDraft]:
        """(fork) 本次没有结论的字段待审行: 保留的值仍被别的独立来源组反对时继续留着待审, 不结成「不再冲突」."""
        drafts: list[ActorFieldReviewDraft] = []
        for row in await self._repo.list_actor_field_reviews(actor_id=actor_id, status=ActorFieldReviewStatus.PENDING):
            if row.field not in VOTE_FIELDS or row.field in drafted:
                continue
            kept = _scalar_of(getattr(actor, row.field, None))
            if found := still_opposed(row.field, kept, row.candidates, actor.raw or {}, resolution):
                drafts.append(
                    ActorFieldReviewDraft(
                        field=row.field,
                        kind=ActorFieldReviewKind.CONFLICT,
                        candidates=found,
                        kept_value=kept,
                        reason=f"保留的 {kept} 仍有别的独立来源给出不同取值 (本次没有参与计票), 保留库内原值待核对",
                    )
                )
        return drafts

    async def _save_field_reviews(
        self,
        actor_id: int,
        actor: Actor,
        resolution: Resolution,
        snapshot_times: Mapping[str, str | None],
        extra: Sequence[ActorFieldReviewDraft] = (),
    ) -> None:
        """独立来源无法定论的字段与被判疑似错人的站点记待审; 本次不再有的待审行一并清掉. ``extra``: 表决之外查出的待审 (女优编号存疑, Q529)."""
        drafts = [
            ActorFieldReviewDraft(
                field=vote.field,
                kind=ActorFieldReviewKind.CONFLICT,
                candidates={value: [str(s) for s in sites] for value, sites in vote.candidates.items()},
                kept_value=_scalar_of(getattr(actor, vote.field, None)),
                reason=vote.settled  # (fork) 用户定过的值遇到新证据: 写明是什么
                or (
                    "只有一个来源给出新值, 与库内值相差一年以上, 保留库内原值待核对"
                    if vote.single_source
                    else "独立来源各执一词且没有作品佐证, 保留库内原值"
                ),
            )
            for vote in resolution.conflicts
        ]
        drafts.extend(  # 身体数据票数打平: 已采用 (库内值是其中一方就保留库内值, 否则按资料来源顺序), 记已结案的一行 (候选保留, 可改判)
            ActorFieldReviewDraft(
                field=vote.field,
                kind=ActorFieldReviewKind.CONFLICT,
                candidates={value: [str(s) for s in sites] for value, sites in vote.candidates.items()},
                kept_value=_scalar_of(vote.winner),
                reason=vote.tie_reason,
                resolution=AUTO_PRIORITY,
            )
            for vote in resolution.tiebreaks
        )
        drafts.extend(  # (fork) 原本冲突、按规则定了的: 记一行已结案 (依据与候选保留, 可在审核页改判)
            ActorFieldReviewDraft(
                field=vote.field,
                kind=ActorFieldReviewKind.CONFLICT,
                candidates={value: [str(s) for s in sites] for value, sites in vote.candidates.items()},
                kept_value=_scalar_of(
                    getattr(actor, vote.field, None) if vote.winner_site == LIBRARY_SITE else vote.winner
                ),
                reason=vote.settled,
                resolution=AUTO_MAJORITY,
            )
            for vote in resolution.votes.values()
            if vote.settled and not vote.conflict
        )
        drafts.extend(  # 生日只差年份 (月日相同): 已采用 (取档次高的来源), 另一个年份与来源留在这一行
            ActorFieldReviewDraft(
                field=vote.field,
                kind=ActorFieldReviewKind.CONFLICT,
                candidates={value: [str(s) for s in sites] for value, sites in vote.candidates.items()},
                kept_value=_scalar_of(vote.winner),
                reason=(
                    f"只差年份 (月日相同): 采用 {vote.winner} ({vote.winner_site}), 取档次最高的来源"
                    + "; 另一个年份: "
                    + _alt_years_text(vote)
                ),
                resolution=AUTO_PRIORITY,
            )
            for vote in resolution.votes.values()
            if vote.alt_years and not vote.conflict
        )
        drafts.extend(  # (fork) 表决有胜者 (同档按独立来源多数) 但少数来源差得太多: 多数已定, 落败值记成已结案 (有依据, 可在审核页改判), 不进待审 (用户 12-19)
            ActorFieldReviewDraft(
                field=vote.field,
                kind=ActorFieldReviewKind.CONFLICT,
                candidates={value: [str(s) for s in sites] for value, sites in vote.candidates.items()},
                kept_value=_scalar_of(vote.winner),
                reason=f"同档来源按独立来源多数取值: 采用 {vote.winner} ({vote.winner_site}); 落败的值 "
                + "、".join(
                    f"{v} ({'/'.join(str(s) for s in sites)})"
                    for v, sites in vote.candidates.items()
                    if v != vote.winner
                )
                + (f"; 另一个年份: {_alt_years_text(vote)}" if vote.alt_years else ""),
                resolution=AUTO_MAJORITY,
            )
            for vote in minority_conflicts(
                resolution,
                self._config.actor_scraping.birthday_source_tiers,
                self._config.actor_scraping.height_review_gap_cm,
            )
        )
        drafts.extend(await self._still_opposed(actor_id, actor, resolution, {d.field for d in drafts}))  # (fork)
        drafts.extend(  # (fork, Q531)
            _stated_dissent(actor, resolution, {d.field for d in drafts}, self._config.actor_scraping)
        )
        drafts.extend(extra)
        drafts = _one_draft_per_field(drafts)
        drafts.extend(
            ActorFieldReviewDraft(
                field=f"source:{site}",
                kind=ActorFieldReviewKind.SUSPECT,
                candidates={},
                kept_value=None,
                reason=resolution.reasons.get(site, ""),
            )
            for site, status in resolution.status.items()
            if status is SiteStatus.SUSPECT
        )
        closed_from = len(drafts) - sum(1 for s in resolution.status.values() if s is SiteStatus.SUSPECT)  # (fork)
        drafts.extend(
            ActorFieldReviewDraft(
                field=f"source:{site}",
                kind=ActorFieldReviewKind.UNVERIFIED,
                candidates={},
                kept_value=None,
                reason=resolution.reasons.get(site) or "页面主名不是这个演员, 没有作品证据, 未采用",
            )
            for site in sorted(resolution.unvouched_sites)
        )
        drafts.extend(  # 性别未知而放行的站, 没有作品佐证: 与 HELD 同样记一行待审 (提示, 不挡落盘), 性别定下来 / 新挂上影片时会自动重算
            ActorFieldReviewDraft(
                field=f"source:{site}",
                kind=ActorFieldReviewKind.UNVERIFIED,
                candidates={},
                kept_value=None,
                reason=resolution.reasons.get(site) or "性别未知时放行的站, 没有作品佐证, 无法确认是同一个人",
            )
            for site in sorted(resolution.unchecked_sites)
        )
        drafts[closed_from:] = [_closed(draft, resolution) for draft in drafts[closed_from:]]  # (fork) 按规则结案
        await self._repo.replace_actor_field_reviews(actor_id, drafts)
        await self._repo.replace_actor_identity_records(
            actor_id,
            [
                ActorIdentityDraft(
                    site=site,
                    evidence=assessment.evidence.value,
                    status=resolution.status[site].value if site in resolution.status else "",
                    common_films=assessment.common,
                    listed_films=assessment.listed,
                    reason=resolution.reasons.get(site) or assessment.reason,
                    detail=dict(assessment.detail),
                    snapshot_fetched_at=snapshot_times.get(site),
                )
                for site, assessment in resolution.assessments.items()
            ],
            keep_sites=[site for site in _recorded_snapshots(actor.raw) if site not in resolution.assessments],
        )

    async def _recorded_javdb_url(self, actor_id: int, actor_raw: Mapping[str, object]) -> str | None:
        """库里记的 javdb 演员页网址; 身份不是 accepted、快照在冷却 / 待重取、网址不在 javdb 站点的 ``/actors/`` 下时返回 ``None`` (Q229 复审 4)."""
        snapshot = actor_raw.get(SiteName.JAVDB.value)
        recorded = snapshot.get("source_url") if isinstance(snapshot, dict) else None
        if not isinstance(recorded, str) or retry_decision(snapshot) in ("skip", "refetch"):
            return None
        records = await self._repo.list_actor_identity_records(actor_id)
        if not any(r.site == SiteName.JAVDB.value and r.status == "accepted" for r in records):
            return None
        crawler = (await self._factory.get_actor_crawlers([SiteName.JAVDB])).get(SiteName.JAVDB)
        base_url = getattr(crawler, "base_url", None)
        if not isinstance(base_url, str) or not base_url:
            return None
        got, want = urlsplit(recorded.strip()), urlsplit(base_url)
        if got.scheme not in ("http", "https") or got.netloc.lower() != want.netloc.lower():
            return None
        return recorded.strip() if got.path.startswith("/actors/") else None

    async def _expired_snapshot_sites(self, actor: Actor, max_age_days: int) -> set[str]:
        """库里快照超过 ``max_age_days`` 天 (0 = 不看时间) 的站. 快照时间: 第一层 sources.db 当前快照的取得时间优先, 其次快照自带的
        ``fetched_at``, 都没有按过期. 第一层时间晚于 ``Actor.last_scraped_at`` 的也按过期: 那份是被打断的任务取到、没写进库的
        (正常做完的任务先写第一层、结束时才盖时间, 不需要容差). 带失败 / 身份标记的快照由 ``retry_decision`` 另行处理, 这里只管没标记的 (``reuse``)."""
        if max_age_days <= 0 or not actor.raw:
            return set()
        exhausted = actor.data_exhausted_at
        if exhausted is not None:
            if exhausted.tzinfo is None:
                exhausted = exhausted.replace(tzinfo=UTC)
            if datetime.now(UTC) - exhausted < timedelta(days=max_age_days):
                return set()  # 各站已查、来源没有资料: 期内不为缺资料重抓, 满期照常重查
        store = sources_runtime.get_store()
        recorded = (
            await store.current_snapshot_times(subject_kind="actor", subject_key=str(actor.id))
            if store is not None and actor.id is not None
            else {}
        )
        if recorded is None:  # (fork) 来源库读不出: 不知道快照多旧, 这次不按过期处理
            return set()
        limit = datetime.now(UTC) - timedelta(days=max_age_days)
        scraped = actor.last_scraped_at
        if scraped is not None and scraped.tzinfo is None:
            scraped = scraped.replace(tzinfo=UTC)
        expired: set[str] = set()
        for site, snapshot in actor.raw.items():
            if retry_decision(snapshot) != "reuse":
                continue
            moment = recorded.get(site)
            if moment is None and isinstance(snapshot, dict):
                try:
                    moment = datetime.fromisoformat(str(snapshot.get("fetched_at")))
                except ValueError:
                    moment = None
            if moment is not None and moment.tzinfo is None:
                moment = moment.replace(tzinfo=UTC)
            unsaved = site in recorded and scraped is not None and moment is not None and moment > scraped
            if moment is None or moment < limit or unsaved:
                expired.add(site)
        return expired

    async def _keep_confirmed_aliases(
        self,
        actor: Actor,
        blocked: Sequence[str],
        resolution: Resolution,
        results: Mapping[str, ActorMetadata | None],
    ) -> tuple[list[str], dict[int, list[str]]]:
        """(fork, 审查第 3 轮) 拦下的别名 (另一位的展示名) 有作品核对通过的页面列着: 两条实体可能是同一个人, 不撤, 之后记待审 (``_propose_listed_pairs``).
        返回 ``(仍要撤的, 另一位的 id -> 列着她名字的站)``.
        混了别人作品的页面 (``PAGE_MIXED``) 不算核对通过; 通用名多人共用, 列着它说明不了是同一人; 用户判过不是同一个的照撤."""
        declined = await self._repo.list_facet_dedup_declined(FacetKind.ACTOR) if blocked else []
        left: list[str] = []
        pairs: dict[int, list[str]] = {}
        for name in blocked:
            key = identity_key(name)
            sites = [
                site
                for site, assessment in resolution.assessments.items()
                if assessment.evidence is Evidence.CONFIRMED
                and not assessment.detail.get(PAGE_MIXED)
                and resolution.status.get(site) is SiteStatus.ACCEPTED
                and (meta := results.get(site)) is not None
                and key in {identity_key(n) for n in (meta.name, meta.current_name, *meta.aliases) if n}
            ]
            others = [
                other
                for other in (await self._repo.find_actors_like_name(name, exclude_id=actor.id) if sites else ())
                if other.id != actor.id
                and identity_key(other.name) == key
                and not is_generic_name(other.name)
                and not self._stage_names.is_declined([actor.name, other.name], declined)
            ]
            if not others:
                left.append(name)
                continue
            for other in others:
                if other.id is not None:
                    pairs[other.id] = sorted({*pairs.get(other.id, ()), *sites})
        return left, pairs

    async def _decline_borrowed(self, actor_id: int, resolution: Resolution) -> None:
        """(fork) 撤掉了另一位的页面之后, 两人各有各的页面且有正面反证的, 已有的待审记「不是同一人」(``decline_basis``)."""
        borrowed = {s: str(who) for s, a in resolution.assessments.items() if (who := a.detail.get("borrowed_name"))}
        for name in sorted(set(borrowed.values())):
            actor = await self._repo.get_actor(actor_id)
            found = await self._repo.get_actors_by_names([name])
            if actor is None or not found or found[0].id == actor_id:
                continue
            if (why := await decline_basis(self._repo, actor, found[0], without=borrowed)) is None:
                continue
            if await self._repo.decline_pending_actor_pair([actor.name, name], f"{DECLINE_PREFIX}{why}"):
                current().info("actor pair declined: separate pages", actor_id=actor_id, other_id=found[0].id)

    async def _propose_listed_pairs(self, actor_id: int, pairs: Mapping[int, Sequence[str]]) -> None:
        """``_keep_confirmed_aliases`` 认出的可能同一人各记一条待审; 已经合并掉的、任何一方在库里没有影片的不提."""
        for other_id, sites in sorted(pairs.items()):
            actor, other = await self._repo.get_actor(actor_id), await self._repo.get_actor(other_id)
            if actor is None or other is None or actor_id == other_id:
                continue
            if await self._stage_names.has_no_films([actor.name, other.name]):
                continue
            draft = FacetGroupDraft(
                kind=FacetKind.ACTOR,
                names=[actor.name, other.name],
                suggested_canonical=actor.name,
                reason=f"{' / '.join(sites)} 的页面作品与这位核对通过, 又把另一位的展示名列为她的别名: 疑似同一人, 需要人工确认",
                source=FacetDedupSource.CAST_NAME,
            )
            if await self._stage_names.settled_names(draft.names) is not None:
                continue
            if await self._repo.add_pending_facet_dedup(draft) is not None:
                current().info("actor alias pair proposed", actor_id=actor_id, other_id=other_id, sites=list(sites))

    async def _propose_cast_name_merges(
        self, actor: Actor, resolution: Resolution, results: Mapping[str, ActorMetadata | None]
    ) -> None:
        """影片侧证据 (库里影片的网上出演名单写着页面上的名字) 采信了某个站, 而页面上的名字又是库里**另一位**演员的展示名或别名:
        两条实体很可能是同一个人 (改名前后). 只记一条待审 (``FacetDedupSource.CAST_NAME``), 不自动合并; 合并时按 12-16 的决定
        用现艺名、旧署名存为别名 (``suggested_canonical``: 页面主名 / 现名就是哪一方的名字就用哪一方). 用户判过不是同一个的组不再提.
        (fork) 与 sougouwiki 艺名合并同一口径: 只靠多人共用的别名或只有名没有姓的短名连到对方 (``StageNameUpdater.cast_link_weakness``)、
        或对方在库里一部作品都没有时不提."""
        present = [meta for meta in results.values() if meta is not None]
        for site, assessment in resolution.assessments.items():
            meta = results.get(site)
            if meta is None or resolution.status.get(site) is not SiteStatus.ACCEPTED:
                continue
            matched = assessment.detail.get("cast_matched_numbers")
            if not isinstance(matched, list) or not matched:
                continue  # 不是靠影片侧证据采信的
            current_keys = {identity_key(n) for n in (meta.current_name, meta.name) if n}
            page_names = page_entity_names(meta, present)
            for other_id in sorted(await self._stage_names.entity_ids_named(page_names)):
                other = await self._repo.get_actor(other_id)
                if other is None or other.id == actor.id:
                    continue
                if await self._stage_names.cast_link_weakness(other, meta, actor.name) is not None:  # (fork)
                    continue
                if await self._stage_names.has_no_films([other.name]):  # (fork) 合并不影响片库, 不值得请人看
                    continue
                canonical = other.name if identity_key(other.name) in current_keys else actor.name
                # (fork) 写真正连到对方的名字: 名单上写着的那个 (``cast_name``) 可能只是这位自己的
                links = [n for n in page_names if other_id in await self._stage_names.entity_ids_named([n])]
                draft = FacetGroupDraft(
                    kind=FacetKind.ACTOR,
                    names=[actor.name, other.name],
                    suggested_canonical=canonical,
                    reason=(
                        f"{site} 的页面名字「{assessment.detail.get('cast_name')}」写在库里这位的 {len(matched)} 部影片的网上出演名单上, "
                        f"页面又列着另一位演员的名字「{'、'.join(links)}」: 疑似同一人 (改名前后), 需要人工确认"
                    ),
                    source=FacetDedupSource.CAST_NAME,
                )
                if await self._stage_names.settled_names(draft.names) is not None:  # (fork)
                    continue
                if await self._repo.add_pending_facet_dedup(draft) is not None:
                    current().info("actor cast-name merge proposed", actor_id=actor.id, other_id=other_id, site=site)

    async def _propose_cast_namesakes(self, actor_id: int, *, sync_nfo: bool = False) -> int:
        """(fork) 名字极像的两位里一位是影片名单写错一个字建出来的 (含多人片, ``miscredit_merge``): 直接合并.
        单人片里两个以上独立来源把她和名字极像的另一位互相写错 (``actor_cast_namesake.pair_votes``): 证据够的直接合并
        (``namesake_merge``: 留别的来源写的那个名字, 记 ``auto_merged``, 审核页可撤销; 已有的同一对待审随之撤回), 其余记「可能同一人」待审.
        待审的建议名取库里影片多的一位 (一样多取 id 小的), 与先刮到谁无关. 有票就不看 ``settled_names`` 按资料页与身材的推断;
        用户判过不是同一个的、任何一方在库里没有影片的不合也不提, 已有同一对待审的不重复提. 返回这位演员之后对应的 id (被并进另一位时是那一位的)."""
        actor = await self._repo.get_actor(actor_id)
        if actor is None:
            return actor_id
        others = [
            other_id
            for other_id, name in await self._repo.list_actor_display_names()
            if other_id != actor_id and alike_names(actor.name, name)
        ]
        if not others:
            return actor_id
        declined = await self._repo.list_facet_dedup_declined(FacetKind.ACTOR)
        for other_id in others:
            actor = await self._repo.get_actor(actor_id)  # 上一轮可能刚合并过
            other = await self._repo.get_actor(other_id)
            if actor is None or other is None or other_id == actor_id:
                continue
            ranked = [
                (-len(await self._repo.get_actor_film_numbers(person_id)), person_id, person)
                for person_id, person in ((actor_id, actor), (other_id, other))
            ]
            first, second = (person for *_, person in sorted(ranked, key=lambda item: item[:2]))
            names = [first.name, second.name]
            if self._stage_names.is_declined(names, declined) or await self._stage_names.has_no_films(names):
                continue
            films = await pair_votes(self._repo, first, second)
            prefix = "单人片别的来源把"
            found = await namesake_merge(self._repo, self._stage_names, first, second) if films else None
            if found is None:
                prefix = "影片名单写错一个字: 别的来源把"
                found = await miscredit_merge(self._repo, self._stage_names, first, second)
            if found is not None:
                gone, kept, basis = found
                draft = FacetGroupDraft(
                    kind=FacetKind.ACTOR,
                    names=[gone.name, kept.name],
                    suggested_canonical=kept.name,
                    reason=f"{prefix}「{gone.name}」署成「{kept.name}」, 是同一人: {basis}",
                    source=FacetDedupSource.CAST_NAME,
                )
                merged = await self._repo.merge_facet_group(
                    FacetKind.ACTOR,
                    draft.names,
                    kept.name,
                    review=(draft, FacetDedupStatus.AUTO_MERGED),
                )
                if merged is not None:
                    assert kept.id is not None
                    if gone.id == actor_id:
                        actor_id = kept.id
                    await follow_nfo(
                        self._repo, merged.change, sync_nfo=sync_nfo, enabled=self._config.facet_dedup.sync_nfo
                    )
                    current().info("actor cast namesake merged", actor_id=kept.id, merged_id=gone.id)
                continue
            if not films or await self._repo.has_pending_facet_dedup(FacetKind.ACTOR, names):
                continue
            draft = FacetGroupDraft(
                kind=FacetKind.ACTOR,
                names=names,
                suggested_canonical=first.name,
                reason=(
                    f"{len(films)} 部单人片别的来源把一位署成另一位 ({describe_votes(films)}), 两人展示名极像:"
                    " 疑似同一人, 需要人工确认"
                ),
                source=FacetDedupSource.CAST_NAME,
                namesake=True,
            )
            if await self._repo.add_pending_facet_dedup(draft) is not None:
                current().info("actor cast namesake proposed", actor_id=actor_id, other_id=other_id)
        return actor_id

    async def _apply_stage_name(
        self, actor_id: int, meta: ActorMetadata | None, *, sync_nfo: bool = False
    ) -> tuple[int, int]:
        """按最新艺名切换展示名 (``StageNameUpdater.apply``), sougouwiki 结果被采信时并处理重复演员; 返回 (之后要推送到媒体服务器的演员 id, 因只靠多人共用别名而没提出待审的对数)."""
        if meta is None or not (meta.current_name or meta.aliases):
            meta = (
                ActorMetadata()
            )  # (fork) 没有 sougouwiki 结果也按 avbase / minnano 定最新艺名 (只改名, 没有页面标题里的别的艺名可并)
        try:
            outcome = await self._stage_names.apply(actor_id, meta, sync_nfo=sync_nfo)
        except ValueError as exc:
            # 档案已经写好; 改名与合并遇到并发的名字冲突时不让整个刮削失败, 留给下一次.
            current().warning("actor stage name skipped", actor_id=actor_id, error=str(exc))
            return actor_id, 0
        if outcome.renamed or outcome.merged:  # (fork) 最新艺名是带年份的页面名时, 库里没有同名的另一位就当场去掉年份
            await drop_year_marker(
                self._repo,
                outcome.actor_id or actor_id,
                sync_nfo=sync_nfo,
                enabled=self._config.facet_dedup.sync_nfo,
            )
        return outcome.actor_id or actor_id, outcome.shared_alias_skipped

    async def _followups(self, actor_id: int, overview: str | None) -> list[FollowupTask]:
        """有简介要翻译时推送由翻译任务在处理完后入队 (先翻后推, 服务器上不会先出现原文); 否则直接推送.

        (fork) 现有原文已经译过 (或不用译) 时不排翻译: 任务虽然什么都不做, 全库重算时几千条挨个占「任务启动间隔」也要几个小时."""
        translate = overview_translate_followups(actor_id, overview, self._config)
        if translate and not await self._repo.list_overview_translate_candidates(
            actor_ids=[actor_id], include_manual=True
        ):
            translate = []
        if not translate:  # (fork) 只有一句话介绍要译时也排
            translate = overview_translate_followups(actor_id, await self._untranslated_tagline(actor_id), self._config)
        return translate or self._media_server_followups(actor_id)

    async def _untranslated_tagline(self, actor_id: int) -> str | None:
        """(fork) 该演员还没有译文记录、又需要翻译的一句话介绍."""
        target = self._config.scraping.field_language.get(MetadataField.PLOT)
        actor = await self._repo.get_actor(actor_id)
        tagline = actor.tagline if actor is not None else None
        if not tagline or target is None or not needs_llm_translation(tagline, target):
            return None
        row = (await self._repo.tagline_translations([tagline])).get(tagline)
        return None if row is not None and not is_translation_refusal(row.translated_text) else tagline

    def _media_server_followups(self, actor_id: int) -> list[FollowupTask]:
        """刮削成功后把该演员推送到媒体服务器; 未配置或开关关闭时不入队."""
        if not self._config.media_server.enabled or not self._config.actor_scraping.auto_push:
            return []
        return [
            FollowupTask(
                key=f"actor-push:{actor_id}",
                task_type=TaskType.ACTOR_PUSH,
                payload=ActorPushPayload(actor_ids=[actor_id]).model_dump(mode="json"),
                priority=-1,
            )
        ]


def _add_followups(result: TaskResult[ActorScrapeResult], extra: Sequence[FollowupTask]) -> None:
    """(fork) 当场重核排出的后续任务并进本次返回值: 同键只留一条, 后算的 (看到的是更新后的资料) 取代先前的.
    同一位既要翻译又要直接推送时去掉推送 (翻译完由它排推送, 不会先推出原文). 本次任务失败时这些照样要建."""
    if not extra:
        return
    merged = {item.key: item for item in (*result.followups, *extra)}
    for key in [k for k in merged if k.startswith("actor-overview-translate:")]:
        merged.pop(f"actor-push:{key.partition(':')[2]}", None)
    result.followups = list(merged.values())
    if not result.success:
        result.keep_followups = True


def _paused_followup(payload: ActorScrapePayload, sites: Sequence[str]) -> FollowupTask:
    """(fork) 任务别的部分照做完了, 暂停的站另排一条只请求它们的补抓 (执行器在暂停期间不认领)."""
    return FollowupTask(
        key=f"actor-paused:{payload.actor_id}",
        task_type=TaskType.ACTOR_SCRAPE,
        payload=ActorScrapePayload(
            actor_id=payload.actor_id,
            only_sites=list(sites),
            refresh_sites=[s for s in payload.refresh_sites if s in sites],
            no_organize=True,
        ).model_dump(mode="json"),
        priority=SITE_BACKFILL_PRIORITY,
    )


def _rescued_by_dmm_id(
    results: Mapping[str, ActorMetadata | None], resolution: Resolution, ids: Collection[str]
) -> list[str]:
    """(fork) 没采用的页里, 给的 FANZA 编号就是她唯一的 DMM 女优编号的站.

    只动没采用的页: 编号一致的判定不带作品重合明细, 换到已采用的页上会丢掉认人依据、让它带的生日反过来否掉别的页.
    有两个以上编号 (名下混了人或官方重复登记) 时一个都不用."""
    if len(ids) != 1:
        return []
    return [
        site
        for site, meta in results.items()
        if meta is not None
        and resolution.status.get(site) is not SiteStatus.ACCEPTED
        and str(meta.provider_ids.get("fanza") or "").strip() in ids
    ]


def known_ids_for(provider_ids: Mapping[str, str] | None, site_ids: Mapping[str, Collection[str]]) -> dict[str, str]:
    """(fork) 这位演员已知的站点编号 (给 dmm、wikidata 与 tmdb 查人): ``wikidata`` 的 Q 号、``fanza`` 女优编号与 ``tmdb`` 人物编号.

    FANZA 编号先取演员档案里记的 (取自 wikipedia 快照的 P9781), 没有再取影片署名给的 (``site_ids["dmm"]``, 调用方传
    ``Repository.get_actor_dmm_ids``: 含 r18dev 以展示名署名的; 只有一个编号才用: 两个以上是实体里混了同名的人)."""
    out: dict[str, str] = {}
    qid = normalize_id("wikidata", (provider_ids or {}).get("wikidata"))
    if qid:
        out["wikidata"] = qid.upper()
    fanza = normalize_id("fanza", (provider_ids or {}).get("fanza"))
    if not fanza:
        dmm = set(site_ids.get("dmm", ()))
        fanza = next(iter(dmm)) if len(dmm) == 1 else None
    if fanza:
        out["fanza"] = fanza
    if tmdb := normalize_id("tmdb", (provider_ids or {}).get("tmdb")):
        out["tmdb"] = tmdb
    return out


def _any_needs_romaji(crawlers: Iterable[object]) -> bool:  # (fork) javdatabase 罗马字查找名
    return any(getattr(c, "needs_romaji_name", False) is True for c in crawlers)


def _names_for(crawler: object, names: Sequence[str], romaji: Sequence[str]) -> Sequence[str]:  # (fork)
    """需要罗马字名的来源: 原查找名之后追加 r18dev 罗马字名 (已在查找名里的不重复); 其它来源原样."""
    if getattr(crawler, "needs_romaji_name", False) is not True or not romaji:
        return names
    # (fork) Q227 更正: r18dev 的罗马字本来就是「名 姓」, 与 javdatabase 演员页地址 (名-姓) 同序, 原样用 (12-16 日志: 反序后首查
    # 140 次里 134 次 404). 查找名里别的来源存的同词集拉丁名 (多为「姓 名」, 如 Onodera Mayu) 排在前面会先被拿去查; 爬虫按词集去重,
    # 后面追加的罗马字名同一个人轮不到: 就地换成罗马字的写法. 爬虫查不到仍会回退试反序.
    by_words = {_word_key(r): r for r in romaji}
    names = [by_words.get(_word_key(n), n) if n.isascii() else n for n in names]
    have = {n.casefold() for n in names}
    return [*names, *(r for r in romaji if r.casefold() not in have)]


def _word_key(name: str) -> tuple[str, ...]:  # (fork)
    """拉丁名的词集 (小写、去标点、排序): 姓名序不同的写法同键."""
    return tuple(sorted(re.findall(r"[a-z0-9]+", name.casefold())))


MAX_SELF_RECHECKS = 3
"""(fork) 一次刮削里她自己最多当场重核几次 (``_scrape_settled``)."""


def _snapshot_birth_years(actor: Actor) -> set[int]:
    """(fork) 这位的快照里, 主名就是她展示名的页面给的出生年份 (维基类不算: 短名字的维基页多是同名的别人). 不读库里现值与判定记录:
    它们在同一遍重算里也会变, 结果就随处理顺序变."""
    key = identity_key(actor.name)
    return {
        year
        for site, page in (actor.raw or {}).items()
        if site not in ("wikipedia", "wikidata") and isinstance(page, dict)
        if identity_key(str(page.get("name") or "")) == key
        if (year := _birth_year(page.get("birthday"))) is not None
    }


def _birth_year(value: object) -> int | None:  # (fork)
    text = str(value or "")
    return int(text[:4]) if len(text) >= 4 and text[:4].isdigit() else None


def _ascii_fold(text: str) -> str:  # (fork)
    """去掉长音符 / 变音符 (Ōtsuki → Otsuki), 站点按 ASCII 罗马字拼地址; 空白归一成单个空格; 含控制字符 (r18 里有 ``Hikaru\n2`` 这类脏值)
    或折完仍含非 ASCII 的丢弃 (返回空串)."""
    if any(unicodedata.category(c) == "Cc" for c in text):
        return ""
    folded = "".join(c for c in unicodedata.normalize("NFKD", text) if not unicodedata.combining(c))
    folded = " ".join(folded.split())
    return folded if folded.isascii() else ""


@dataclass(frozen=True, slots=True)
class QueueLimit:
    """(fork) 一个站这次取回的排队时间钟与上限 (``handlers/actor_defer.py``); 超限的站名记进 ``deferred``."""

    clock: QueueClock
    cap: float | None
    deferred: set[str]
    found_urls: dict[str, str] = field(default_factory=dict)


def _site_halted(crawler: object, site: SiteName) -> bool:
    """(fork) 这个来源的主机正在整站暂停 (``proxy_pool.HOST_LIMITS`` 的 ``pause_all``)."""
    return _halted_left(crawler, site) > 0


def _halted_left(crawler: object, site: SiteName) -> float:
    """(fork) 这个来源的主机还要整站暂停多少秒."""
    web = getattr(getattr(crawler, "client", None), "web_client", None)
    router = getattr(web, "exit_router", None)
    return router.halted_left(str(site)) if isinstance(router, ExitRouter) else 0.0


async def _fetch_site(
    site: SiteName,
    crawler: ActorFetcher | None,
    names: Sequence[str],
    raw_cache: Mapping[str, object],
    stale_fallback: set[str] | None = None,
    observations: list[SiteObservation] | None = None,
    attempts: list[FetchAttempt] | None = None,
    only_changed: bool = False,
    queue: QueueLimit | None = None,  # (fork)
    legacy_raw: Mapping[str, object] | None = None,  # (fork)
    force_retry: bool = False,  # (fork)
    known_url: str | None = None,  # (fork) 库里已记、身份判定通过的详情页网址 (``accepts_known_url`` 的来源跳过搜索)
    offline: bool = False,
    expired: bool = False,
    remembered: bool = False,  # (fork) 期限内 / 本任务里答过「没有」: 不请求
    resumed: ActorMetadata | None = None,  # (fork) 本任务打断前取到的: 当作这次取到, 不请求
    rejected: Collection[str] = (),  # (fork, Q315) 判成另一个人的页面网址: 查到它当没命中
) -> tuple[ActorMetadata | None, bool]:
    """单站获取. 缓存命中与爬虫缺失都不发请求; 其余按查找名逐个尝试. 返回结果与是否命中缓存.

    库里带 ``_stale`` 的快照按 ``aggregate/stale.py::retry_decision`` 处理: 失败类在冷却期内照常复用 (不请求); 冷却已过与非失败类
    先重新请求一次, 请求不到才退回用它 (记入 ``stale_fallback``, 不算缓存命中, 库里保留旧快照并更新标记).

    ``only_changed`` (fork, 月度核对): 库里快照没有失败 / 身份标记时也先请求一次, 请求不到退回旧快照 (同 ``retry``);
    请求到的内容与库里快照相同 (``handlers/actor_refresh.py::snapshot_unchanged``) 时返回库里快照并按缓存命中处理 (库里原样不动).

    ``observations`` / ``attempts`` 给出时收第一层观测 (与影片同口径): 真请求拿到快照记进前者 (缓存复用的不收), 没找到 / 出错记进后者.
    **原文页只存声明了截取 (``capture_detail``) 的来源** (D1 = a 放宽到 minnano 等): 其它演员爬虫不截;
    这些页面随快照存进第一层, minnano 的给作品兜底来源 ``minnano_film`` 复用; 失败尝试 (``attempts``) 只有 ``keeps_miss_pages`` 的来源带页面.
    ``known_url`` 给出时先直接取该页 (跳过搜索), 名字对不上或取不到就退回按名字搜索.
    """
    rec = current()
    snapshot = raw_cache.get(site)
    if offline:
        # 离线重算身份: 库里的快照就是结果 (带失败 / 身份标记的也照用, 只重算判定), 没有快照的站不请求
        stored = _actor_from_raw(snapshot)
        if stored is not None:
            rec.info("actor site cache hit (offline)", site=site)
            rec.note_cache_hit(site)
        return stored, stored is not None
    if resumed is not None:
        # (fork) 本任务打断前取到、已写进第一层的: 优先于库里快照 (不论过期与否都是它新), 按这次取到返回 (调用方不再写第一层)
        rec.info("actor site resumed", site=site)
        rec.record_site_outcome(site=site, outcome=SiteOutcomeKind.OK)
        if observations is not None:  # 点名重取的完成标记看它 (``refresh_settled``)
            observations.append(
                SiteObservation(
                    key=str(site),
                    payload=resumed.model_dump(exclude_none=False),
                    detail_url=resumed.source_url,
                    fetched_at=datetime.now(UTC),
                    pages=[],
                )
            )
        return resumed, False
    decision = retry_decision(snapshot)
    if decision == "skip":
        # 只有影片快照会带 _identity; 演员快照万一带了 (另一个人 / 身份未定) 又在失败冷却期内: 不请求也不当缓存用.
        rec.info("actor site skipped: identity-marked snapshot in failure cooldown", site=site)
        return None, False
    retry_first = (
        decision == "retry"
        or (only_changed and decision == "reuse")
        or (force_retry and decision in ("reuse", "cooling"))  # (fork) 补抓任务: 被放一边的站不看失败冷却
        or (expired and decision == "reuse")  # 快照超过 ``actor_scraping.cache_max_age_days``
    )  # (fork)
    if decision == "refetch":
        snapshot = None
    cached = _actor_from_raw(snapshot)
    if cached is not None and not retry_first:
        rec.info("actor site cache hit", site=site)
        rec.note_cache_hit(site)
        return cached, True

    def _fall_back() -> tuple[ActorMetadata | None, bool] | None:
        if queue is not None and str(site) in queue.deferred and not (retry_first and cached is not None):
            # (fork) 排队太久先放一边: 退回库里的旧快照 (不看 use_cache), 否则这个站的字段 (如 javdb 头像) 会从合并结果里丢掉
            legacy = legacy_raw.get(site) if legacy_raw is not None else None
            if legacy is not None and retry_decision(legacy) not in ("skip", "refetch"):
                legacy_meta = _actor_from_raw(legacy)
                if legacy_meta is not None:
                    if stale_fallback is not None:
                        stale_fallback.add(str(site))
                    return legacy_meta, False
        if retry_first and cached is not None:
            if stale_fallback is not None:
                stale_fallback.add(str(site))
            return cached, False
        return None

    if crawler is None:
        rec.warning("actor crawler unavailable", site=site)
        rec.record_site_outcome(site=site, outcome=SiteOutcomeKind.FAILED, reason=FailureReason.CRAWLER_UNAVAILABLE)
        return _fall_back() or (None, False)

    started_at = time.monotonic()
    attempted: list[bool] = []
    skipped: list[bool] = []

    exits: list[str | None] = [None]  # (fork, Q487) 查找可能跑在子任务里, 出口名要带回来
    clear_exit()

    def _attempt(
        outcome: str, reason: str | None = None, http_status: int | None = None, mark: str | None = None
    ) -> None:
        attempted.append(True)
        if attempts is not None:
            attempts.append(
                FetchAttempt(
                    key=str(site),
                    outcome=outcome,
                    fetched_at=datetime.now(UTC),
                    reason=reason,
                    pages=list(collector.pages)  # (fork)
                    if isinstance(crawler, ActorCrawler) and crawler.keeps_miss_pages
                    else [],
                    duration_ms=round((time.monotonic() - started_at) * 1000),
                    http_status=http_status,
                    note=encode_asked(  # (fork)
                        asked_keys(str(site), names, known_site_ids.get() or {}, known_url, current_person().birthday)
                    )
                    if outcome == "miss"
                    else mark,
                    exit=exits[0],  # (fork)
                )
            )

    searched: list[str] = []
    searched_urls.set(
        searched
    )  # (fork, Q230) 爬虫搜索阶段把拿到的详情页网址追加进来 (任务上下文是拷贝, 共享列表带得出来)

    async def _tracked_lookup() -> ActorMetadata | None:
        try:
            return await _lookup_names()
        finally:
            exits[0] = last_exit()  # (fork)

    async def _by_lookup_name() -> ActorMetadata | None:
        # (fork) 沿用「没有」放在 try 之前: 没发请求, 不记尝试, 「没有」的期限从真问的那次算
        if remembered:
            skipped.append(True)
            raise SourceError(FailureReason.NOT_FOUND, detail=REMEMBERED_MISS)
        try:
            async with crawler.visit() if isinstance(crawler, ActorCrawler) else nullcontext():  # (fork)
                if queue is not None:  # (fork)
                    return await fetch_with_queue_cap(_tracked_lookup, queue.clock, queue.cap)
                return await _tracked_lookup()
        except SourceError as exc:
            # (fork) 来源被失败暂停 = 没发请求: 第一层不记尝试 (同影片). 几个 IP 接连被限而整站暂停的来源同样处理 (引起暂停的
            # 那个请求也算), 任务留到暂停结束
            if exc.detail == BROWSER_PAUSED_DETAIL or (
                exc.reason not in _LOOKUP_MISS_REASONS and _site_halted(crawler, site)
            ):
                skipped.append(True)
                if (paused := _PAUSED_SITES.get()) is not None:
                    paused.add(str(site))
                if (lefts := _PAUSE_LEFT.get()) is not None and (left := _halted_left(crawler, site)) > 0:
                    lefts[str(site)] = left
            elif exc.detail == QUEUE_CAP_DETAIL and queue is not None:  # (fork) 排队太久先放一边 = 没发完请求, 不记尝试
                queue.deferred.add(str(site))
                if searched:  # (fork, Q230) 搜索已完成才放弃的: 把搜到的详情页带进补抓
                    queue.found_urls[str(site)] = searched[-1]
                skipped.append(True)
            elif (
                exc.detail in SKIP_DETAILS
            ):  # 熔断 / 停用 / 预算 / 闸门拦下 = 没真发请求, 第一层不记尝试 (后面也不补记 miss)
                skipped.append(True)
            else:
                status, mark = attempt_marks(exc.detail, exc.http_status)  # (fork, Q487)
                _attempt("miss" if exc.reason is FailureReason.NOT_FOUND else "error", str(exc.reason), status, mark)
            raise
        except Exception as exc:
            _attempt("error", type(exc).__name__)
            raise

    async def _by_known_url() -> ActorMetadata | None:
        """(fork) 库里已记有这位演员在本站的详情页网址且身份判定通过 (``known_url``): 直接取页, 跳过搜索. 取到的名字 / 别名与查找名
        都对不上 (或页面取不到) 时当作没用上, 退回按名字搜索, 这次取到的页面也不留."""
        if known_url is None or known_url in rejected:  # (fork, Q315)
            return None
        if not (isinstance(crawler, ActorCrawler) and crawler.accepts_known_url):
            return None
        try:
            meta = await crawler.fetch_known(known_url)
        except SourceError as exc:
            if exc.reason not in _LOOKUP_MISS_REASONS:
                raise
            collector.pages.clear()
            return None
        if meta is None:
            collector.pages.clear()
            return None
        found = {n for n in (meta.name, *meta.aliases) if n}
        if not any(is_same_name(known, wanted) for known in found for wanted in names):
            rec.info("actor known url mismatch, falling back to search", site=site, url=known_url)
            collector.pages.clear()
            return None
        rec.info("actor known url used: search skipped", site=site, url=known_url)
        return meta

    async def _lookup_names() -> ActorMetadata | None:
        last_error: SourceError | None = None
        tried: set[str] = set()
        known_meta = await _by_known_url()  # (fork)
        if known_meta is not None:
            return known_meta
        for name in names:
            # 不同写法落到同一个请求 (同一地址 / 检索词) 时只试一次: 异体字变体常和真名编码后相同.
            key = crawler.request_key(name) if isinstance(crawler, ActorCrawler) else name
            if key in tried:
                continue
            tried.add(key)
            try:
                meta = await fetch_as_actor(crawler, name)  # (fork) 主机门里演员请求优先
            except SourceError as exc:
                if exc.reason not in _LOOKUP_MISS_REASONS:
                    raise
                last_error = exc
                continue
            if meta is not None and meta.source_url and normalize_detail_url(meta.source_url) in rejected:
                rec.info("actor rejected page skipped", site=site, url=meta.source_url, lookup_name=name)
                continue
            if meta is not None:
                rec.info("actor site hit", site=site, lookup_name=name)
                return meta
        if last_error is not None:
            raise last_error
        return None

    with collect_details() as collector:  # (fork) 声明了截取的来源的页面随快照存进第一层
        fetched = await invoke_source(site, _by_lookup_name)
    if fetched is None:
        if not attempted and not skipped:
            _attempt("miss")
        return _fall_back() or (None, False)
    if fetched.source_url:
        # 与影片同口径 (aggregate/engine.py::_fetch_one): 详情网址去掉搜索名次之类的无关参数, 同一页内容不变时哈希才稳定;
        # 在写第一层与写 Actor.raw 之前改, 两处看到同一份
        fetched.source_url = normalize_detail_url(fetched.source_url)
    unchanged = only_changed and retry_first and cached is not None and snapshot_unchanged(snapshot, fetched)  # (fork)
    if observations is not None:
        observations.append(
            SiteObservation(
                key=str(site),
                payload=fetched.model_dump(exclude_none=False),
                detail_url=fetched.source_url,
                fetched_at=datetime.now(UTC),
                pages=list(collector.pages),  # (fork) 只有声明了截取的来源才有页面
                duration_ms=round((time.monotonic() - started_at) * 1000),
            )
        )
    if unchanged:  # (fork)
        rec.info("actor site unchanged", site=site)
        return cached, True
    return fetched, False


def refresh_settled(
    site: SiteName,
    refresh_sites: Collection[str],
    observations: Sequence[SiteObservation],
    attempts: Sequence[FetchAttempt],
) -> bool:
    """(fork) 这次真请求了 ``site`` 并得到确定的结果: 取到了演员页 (内容与库里相同也算), 或各查找名都确定查无此人
    (``miss``: 演员页已经 404, 再请求也一样, 审核第 3 轮 S2). 出错、限速、被放一边、只用了缓存的都不算."""
    if site not in refresh_sites:
        return False
    if any(item.key == site for item in observations):
        return True
    tried = [item for item in attempts if item.key == site]
    return bool(tried) and all(item.outcome == "miss" for item in tried)


def _changed_sites(
    results: Mapping[SiteName, ActorMetadata | None], cache_hits: Collection[str], stale_fallback: Collection[str]
) -> list[str]:
    """(fork) 本次真取到、且与库里快照不同 (或库里原本没有) 的站; 缓存命中 / 内容没变与退回旧快照的站不算."""
    return [
        str(site)
        for site, meta in results.items()
        if meta is not None and str(site) not in cache_hits and str(site) not in stale_fallback
    ]


def _alt_years_text(vote: FieldVote) -> str:
    return "; ".join(f"{v} ({'、'.join(str(x) for x in sites)})" for v, sites in vote.alt_years)


def _one_draft_per_field(drafts: Sequence[ActorFieldReviewDraft]) -> list[ActorFieldReviewDraft]:
    """同一个字段只留一条草稿 (``actor_field_reviews`` 每个演员每个字段一行, 唯一约束): 需要人审的 (没有 ``resolution``) 压过程序已结案的,
    同类的合成一条, 理由并在一起; 来源是 ``source:`` 的各站互不相同, 原样保留."""
    merged: dict[str, ActorFieldReviewDraft] = {}
    for draft in drafts:
        prior = merged.get(draft.field)
        if prior is None:
            merged[draft.field] = draft
            continue
        keep, other = (prior, draft) if (not prior.resolution) or draft.resolution else (draft, prior)
        reason = keep.reason if other.reason in keep.reason else f"{keep.reason}; {other.reason}"
        merged[draft.field] = replace(keep, reason=reason)
    return list(merged.values())


def _closed(draft: ActorFieldReviewDraft, resolution: Resolution) -> ActorFieldReviewDraft:
    """(fork) 来源待审按规则结案 (``aggregate/actor_unverified.py``); 没有结论的原样."""
    found = resolution.closures.get(draft.field.partition(":")[2])
    if found is None:
        return draft
    code, reason, digest = found
    return replace(draft, reason=reason, resolution=code, evidence_digest=digest)


def _stated_dissent(
    actor: Actor, resolution: Resolution, listed: set[str], settings: ActorScrapingConfig
) -> list[ActorFieldReviewDraft]:
    """(fork, Q531) 表决看不见的两种分歧, 只记待审行、不改值: 资料页简介写明生日改正为另一天; 只填空来源的身高差到进审核的门槛
    (清单 B-18)."""
    raw = actor.raw or {}
    out: list[ActorFieldReviewDraft] = []
    said: dict[str, list[str]] = {}
    for site, meta in raw.items():
        if not isinstance(meta, Mapping) or resolution.status.get(site) is not SiteStatus.ACCEPTED:
            continue
        stated = corrected_birthday(str(meta.get("overview") or ""))
        if stated and actor.birthday and stated != actor.birthday:
            said.setdefault(stated, []).append(site)
    if said:
        vote = resolution.votes.get("birthday")
        candidates = {v: [str(s) for s in sites] for v, sites in (vote.candidates if vote else {}).items()}
        for day, sites in said.items():
            candidates[day] = list(dict.fromkeys([*candidates.get(day, []), *map(str, sites)]))
        out.append(
            ActorFieldReviewDraft(
                field="birthday",
                kind=ActorFieldReviewKind.CONFLICT,
                candidates=candidates,
                kept_value=actor.birthday,
                reason=f"资料页简介写明生日改正为 {'、'.join(said)}, 与库内值不同, 请核对",
                evidence_digest="stated",  # 按多数结掉的同一组候选要重开
            )
        )
    if "height" not in listed and (
        found := outside_height_dissent(actor.height, raw, resolution, settings.height_review_gap_cm)
    ):
        vote = resolution.votes.get("height")
        backing = vote.candidates.get(str(actor.height), ()) if vote else ()
        out.append(
            ActorFieldReviewDraft(
                field="height",
                kind=ActorFieldReviewKind.CONFLICT,
                candidates={str(actor.height): [str(x) for x in backing], **found},
                kept_value=actor.height,
                reason=f"保留 {actor.height} 厘米; 只填空来源给出的值差得太多: "
                + "、".join(f"{v} ({'/'.join(sites)})" for v, sites in found.items()),
                evidence_digest="stated",  # 按多数结掉的同一组候选要重开
            )
        )
    return out


def _scalar_of(value: object) -> str | int | None:
    return value if isinstance(value, (str, int)) else None


def _actor_from_raw(payload: object) -> ActorMetadata | None:
    """从 Actor.raw 站点快照还原; 非法字段降级为未命中."""
    if not isinstance(payload, dict):
        return None
    try:
        return ActorMetadata.model_validate(payload)
    except ValidationError:
        return None


def _unique_sites(sites: list[SiteName]) -> list[SiteName]:
    seen: set[SiteName] = set()
    out: list[SiteName] = []
    for site in sites:
        if site in seen:
            continue
        seen.add(site)
        out.append(site)
    return out


def _adoption_still_valid(detail: Mapping[str, object], meta: ActorMetadata | None, site: str) -> bool:
    """人工确认「页面就是这个演员」只认确认时看到的那份页面: 这次取到 / 读到的快照指纹与确认时记的不同就失效 (回到按作品核对判定).
    这次没有这个站的结果、或确认时没记指纹 (旧记录) 时照旧认."""
    recorded = detail.get("adopted_fingerprint")
    if meta is None or not isinstance(recorded, str):
        return True
    if snapshot_fingerprint(meta) == recorded:
        return True
    current().info("actor source adoption invalidated: page changed", site=site)
    return False


def _recorded_snapshots(raw: Mapping[str, object] | None) -> dict[str, ActorMetadata]:
    """``Actor.raw`` 里存着的全部站点快照 (写坏的忽略), 带 ``_stale`` 的 (这次没取到) 也算.

    只用来认「哪些站记录过这个别名」与上次的锚: 记录者算多了只会让别名更难被信任, 算少了 (例如漏掉这次没取到的站)
    会把错配时并进来的别名当成手工别名无条件信任 (Q181 复审).
    """
    out: dict[str, ActorMetadata] = {}
    for site, payload in (raw or {}).items():
        if isinstance(payload, dict):
            try:
                out[site] = ActorMetadata.model_validate(payload)
            except ValidationError:
                continue
    return out
