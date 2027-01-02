"""(fork) 只影响一部分存量的规则登记 (``RuleChange.affected_only``): 各自挑出受影响的影片 / 演员, 自动重跑只算这些, 不整库重算.

挑的时候宁可多几部, 不能漏: 漏掉的不会再有人去算. 说不清影响哪些的登记不要标 ``affected_only``.
"""

from __future__ import annotations

import asyncio
import json
import re
from collections.abc import AsyncIterator, Awaitable, Callable, Collection, Mapping, Sequence
from datetime import date, timedelta
from typing import TYPE_CHECKING

from parsel import Selector

from ..aggregate.actor_conflict_settle import library_birthday_unbacked  # (fork)
from ..aggregate.actor_dup import normalize_id
from ..aggregate.actor_identity import (
    CLAIM_HELD,
    CROSS_SITE_MIN_COMMON,
    FILL_ONLY,
    PAGE_MIXED,
    PASSIVE_SITES,
    RIVAL_PAGE,
    VOTE_FIELDS,
    ZERO_OVERLAP,
    Evidence,
    SiteStatus,
    backed_birthdays,
    body_contradiction,
    drop_lone_stash_box,
    group_birthday_conflict,
    identity_key,
    is_other_birthday,
    is_unnamed_page,
    known_name_origins,
    second_source_tier,
    source_group,
    witness_group,
)
from ..aggregate.actor_identity_rules import IdentityRules
from ..aggregate.actor_merge import (
    ACTOR_MIN_INDEPENDENT_SOURCES,
    CAST_CLEANED_SITES,
    LEGACY_NFO_KEY,
    NON_INDEPENDENT_SITES,
    OFFICIAL_ACTOR_SITES,
    corroborate_only,
    is_role_name,
    site_group,
)
from ..aggregate.actor_overview_pick import has_facts, is_thin_overview
from ..aggregate.actor_pair_settle import page_ref, pages_listing_both
from ..aggregate.actor_second_evidence import Side, trusted_snapshots
from ..aggregate.actor_unverified import AUTO_UNVERIFIED, ChainKind, other_owner_birthday, unbacked_generic_chain
from ..aggregate.actor_vote import heights_apart, holds_level_figure  # (fork)
from ..aggregate.birthday_precision import PlaceholderTable, lone_new_year, table_from_entries
from ..aggregate.birthday_slip import EARLY_DAY_SITES, SLIP_DAYS, days_apart
from ..aggregate.cast_counter import MIN_NAME_PART
from ..aggregate.cast_ruling import is_stand_in, named_in, writing_key
from ..aggregate.costar_gate import COMPLETE_CAST_SITES, weakly_supported
from ..aggregate.edition_decision import (
    DEFAULT_TOLERANCE,
    EditionFacts,
    EditionTolerance,
    conflicting_minutes,
    evidence_snapshots,
    snapshot_kinds,
)
from ..aggregate.engine import ARCHIVE_RESCUE_SITES, EDITION_COVER_SITES, void_rule_marks
from ..aggregate.given_name import given_only
from ..aggregate.identity import (
    NO_POSITIVE_DIMENSION,
    build_views,
    disc_date_relaxed,
    is_legacy_mark,
    judge_sites,
    reissue_page_of_main,
)
from ..aggregate.latest_stage_name import (
    LATER_MARK,
    ONE_OFF_MARK,
    SHORT_NAME_MARK,
    may_have_newer_name,
    name_usage,
    overlapping_periods,
)
from ..aggregate.media_urls import is_bare_host
from ..aggregate.name_strength import is_generic_name, is_short_kana, is_weak_name
from ..aggregate.rescue import MIN_COSTAR_GROUPS, CostarReason, RescueReason
from ..aggregate.series_gate import not_a_series_reason
from ..aggregate.special_edition import SPECIAL_EDITION_TAG
from ..aggregate.stale import IDENTITY_MARK, REASON_NOT_FETCHED, STALE_MARK, retry_decision, stale_reason
from ..aggregate.title_completion import is_truncated
from ..aggregate.tunables import actor_settings, llm_settings, scraping_settings, unmask_settings  # (fork)
from ..aggregate.unmask import (
    SERIES_NAME_REASONS,
    UNEQUAL_SOURCE_REASON,
    UNRECOGNIZED_COUNT,
    UNRECOGNIZED_GENERIC,
    UNRECOGNIZED_LATIN,
    UNRECOGNIZED_MARKS,
    UNRECOGNIZED_NAME,
    UNRECOGNIZED_PENDING,
    UNRECOGNIZED_PLACE,
    UNRECOGNIZED_SCHOOL,
    UNRECOGNIZED_UNKNOWN,
    UNSEEN_REASON,
    Lexicon,
    UnmaskOptions,
    UnmaskSpan,
    UnmaskStatus,
    dmm_series_id_of,
    load_lexicon,
    new_rules_touch,
    unmask_value,
)
from ..aggregate.unmask_llm import askable, keeps_open
from ..config import HotSettings
from ..crawlers.actor import ActorMetadata
from ..crawlers.actor.avbase_credits import label_alias
from ..crawlers.actor.minnano_overview import parse_minnano_overview
from ..crawlers.editions import FORMAT_KINDS, EditionKind, marker_kind, strip_edition_markers
from ..crawlers.models import FilmActor, MediaMetadata
from ..crawlers.parsing import fold_number
from ..crawlers.same_number import norm_text
from ..crawlers.site_roles import RESCUE_SOURCE_IDS, STUDIO_OFFICIAL_SITES
from ..db.actor_person import locked_fields_of
from ..db.models import ActorFieldReviewStatus, CostarStatus, FacetDedupStatus, FacetKind
from ..db.repos.actor_field_reviews import AUTO_MAJORITY, NAME_OVERLAP_FIELD
from ..enums import ActorField, ActorGender, Language, MetadataField, SiteName
from ..lineage.first_layer import held_in_current
from ..lineage.recompute import RESULTS, differs_movie_ids
from ..lineage.rule_changes_movie import MOVIE_RULES_REPARSE
from ..lineage.store import TRANSLATIONS, VALUES
from ..lineage.translation_link import made_from_voided_text
from ..llm.translator import echoes_source
from ..media.cover_orient import hd_cover_group, is_dmm_dvd, is_hd_host
from ..media.duga_cover import DIFFERENT_PICTURE_NOTE, UNREADABLE_NOTE, USED_NOTE, duga_covers
from ..media.pipeline import first_samples
from ..media.placeholders import is_placeholder_url
from ..parsing.bio_template import figures_only  # (fork)
from ..parsing.bio_text import corrected_birthday, not_intro_tagline
from ..parsing.duration import MGS_RUNTIME_SITES
from ..release_version.detect import usable_snapshots
from ..release_version.service import load_file_facts
from ..sources.reparse import films_reparse_would_change
from ..sources.reparse_actor import OLD_FILM_LIST_CAP
from ..utils.dates import date_precision
from ..utils.language import is_chinese_with_kana  # (fork)
from ..utils.name_key import has_han_or_kana, match_key
from ..utils.text import normalize_long_text, strip_promo_boilerplate
from . import actor_work_index
from .actor_alias_clean import stored_minnano_page
from .actor_avatar import borrowed_image_owner
from .actor_borrowed_name import DECLINE_PREFIX, PAGE_ONLY_MARKER, co_listed_films, stored_borrowed
from .actor_cast_namesake import NamesakeVote, lookalike_ids, miscredit_merge, namesake_votes
from .actor_kept_birthday import page_birthdays  # (fork)
from .actor_stage_name import StageNameUpdater
from .actor_stored_credit import refresh_stored_credit
from .actor_work_index import work_index
from .conflict_rules import load_actor_identity
from .orphan_restore import restore_complete_orphan_actors
from .translate_terms import film_terms

if TYPE_CHECKING:
    from ..db.models import Actor, Metadata
    from ..db.repository import Repository
    from ..lineage.store import LineageStore
    from ..parsing import ContentType
    from ..sources.store import SourcesStore

__all__ = [
    "ACTOR_ACTIONS",
    "ACTOR_TARGETS",
    "MOVIE_TARGETS",
    "OLD_FILM_LIST_CAP",
    "actor_targets",
    "movie_targets",
    "series_evidence_films",
    "weak_casts",
]

_NOT_FRONT_SITES = (
    COMPLETE_CAST_SITES | ARCHIVE_RESCUE_SITES | NON_INDEPENDENT_SITES | {"javtrailers", "surugaya", "avwikidb"}
)
"""不算前两段名单来源的站 (兜底站与旧 NFO)."""


def _front_casts(raw: Mapping[str, Mapping[str, object]]) -> list[tuple[str, list[FilmActor]]]:
    """库里快照中前两段来源给的名单; 判成另一部片 / 身份未定的不算."""
    found: list[tuple[str, list[FilmActor]]] = []
    for key, snapshot in raw.items():
        if key.split(":", 1)[0] in _NOT_FRONT_SITES or retry_decision(snapshot) in ("skip", "refetch"):
            continue
        try:
            actors = MediaMetadata.model_validate(dict(snapshot)).actors
        except ValueError:
            continue
        if actors:
            found.append((key, actors))
    return found


async def weak_casts(repo: Repository, *, asked: bool) -> AsyncIterator[Metadata]:
    """库里名单支持不足 (``costar_gate.weakly_supported``) 的片. ``asked``: 有没有完整演员表来源的快照 (有的离线重算就用得上, 没有的要联网补问).

    只有一个独立来源组的片原来的缺口规则就管, 不在其内."""
    async for meta in repo.iter_shared_casts():
        raw = meta.raw or {}
        if any(key.split(":", 1)[0] in COMPLETE_CAST_SITES for key in raw) is not asked:
            continue
        front = _front_casts(raw)
        if len({site_group(key) for key, _ in front}) < ACTOR_MIN_INDEPENDENT_SOURCES:
            continue
        male = {a.name for _, actors in front for a in actors if a.gender == ActorGender.MALE}
        current = [
            FilmActor(name=n, gender=ActorGender.MALE if n in male else ActorGender.UNKNOWN) for n in meta.actors
        ]
        if not weakly_supported(front, current, {}):
            continue  # 查演员库只会把更多写法认成同一人, 按字面都不缺的不用查
        names = {a.name for _, actors in front for a in actors} | set(meta.actors)
        identity = await load_actor_identity(repo, names, number=meta.number)
        if weakly_supported(front, current, identity):
            yield meta


async def _weak_casts_asked(repo: Repository, lineage: LineageStore, sources: SourcesStore | None) -> set[int]:
    """没问过完整演员表来源的由联网补问 (``RuleChange.refetch_weak``) 处理, 那次刮削本来就按新规则算."""
    return {meta.id async for meta in weak_casts(repo, asked=True) if meta.id is not None}


async def _costar_pages(repo: Repository, lineage: LineageStore, sources: SourcesStore | None) -> set[int]:
    return set(await repo.costar_affected_ids())


async def _other_film_entries(repo: Repository, lineage: LineageStore, sources: SourcesStore | None) -> set[int]:
    return await repo.films_with_other_film_entries()


async def _open_costar_films(repo: Repository, lineage: LineageStore, sources: SourcesStore | None) -> set[int]:
    """(fork) 有待审或只凭资料页补进的共演、没有正面一致而被搁置的来源、片长待审的片."""
    found = await repo.open_costar_film_ids() | await repo.pending_duration_metadata_ids()
    async for metadata_id, raw in repo.iter_identity_marked_raws():
        if any(
            isinstance(snap, Mapping)
            and isinstance(mark := snap.get(IDENTITY_MARK), Mapping)
            and mark.get("state") == "held"
            and mark.get("basis") == NO_POSITIVE_DIMENSION
            for snap in raw.values()
        ):
            found.add(metadata_id)
    return found


async def _given_cast_films(repo: Repository, lineage: LineageStore, sources: SourcesStore | None) -> set[int]:
    """(fork, Q290) 库里名单还是只写名的署名、快照的完整演员表来源又凑得出两个独立站点组全名名单的片.

    库里已经是全名的不挑: 新规则只是让它保持原样, 没有要改的值."""
    found: set[int] = set()
    async for metadata_id, _tags, raw in repo.iter_live_raws():
        short: list[list[str]] = []
        full: dict[str, set[int]] = {}  # 站点组 -> 给过的全名名单人数
        for key, snap in raw.items():
            site = key.split(":", 1)[0]
            if site in NON_INDEPENDENT_SITES or not isinstance(snap, Mapping):
                continue
            names = [
                str(a["name"])
                for a in snap.get("actors") or []
                if isinstance(a, Mapping) and a.get("name") and a.get("gender") != ActorGender.MALE
            ]
            if not names:
                continue
            if given_only(names):
                short.append(names)
            elif site in COMPLETE_CAST_SITES:
                full.setdefault(site_group(site), set()).add(len(names))
        if not any(sum(len(names) in sizes for sizes in full.values()) >= MIN_COSTAR_GROUPS for names in short):
            continue
        meta = await repo.get_metadata(metadata_id)
        if meta is not None and given_only(meta.actors):
            found.add(metadata_id)
    return found


async def _noted_page_costar_films(repo: Repository, lineage: LineageStore, sources: SourcesStore | None) -> set[int]:
    """(fork, Q310 / Q323) 待审共演里有素人百科页带来的说明文字 (含组次、人数说明) 或连写名字的片."""
    return await repo.films_with_noted_page_costars()


async def _mention_changed(repo: Repository, lineage: LineageStore, sources: SourcesStore | None) -> set[int]:
    """(fork) 资料页条目点没点到某人, 新旧判法结论不同的片. 旧判法 (整串子串) 只留在这里挑范围."""
    read: dict[tuple[str, ...], tuple[str, set[str]]] = {}
    key_of: dict[str, str] = {}
    found: set[int] = set()
    for done, (metadata_id, people, texts) in enumerate(await repo.costar_mention_inputs()):
        if done % 100 == 0:
            await asyncio.sleep(0)
        for text in texts:
            if text not in read:
                read[text] = (writing_key(" ".join(text)), named_in(text))
        for names in people:
            for name in names:
                if name not in key_of:
                    key_of[name] = writing_key(name)
            keys = {key for name in names if len(key := key_of[name]) >= MIN_NAME_PART}
            if any(any(key in read[t][0] for key in keys) is not bool(keys & read[t][1]) for t in texts):
                found.add(metadata_id)
                break
    return found


async def _require_sources(sources: SourcesStore | None) -> SourcesStore:
    """(fork) 来源库 (含原文库) 没接上或读不到时不挑片. 抛出 = 登记不记完成, 下次再跑."""
    if sources is None:
        raise RuntimeError("来源库未就绪, 规则重跑留到下次")
    if (reason := await actor_work_index.store_problem(sources)) is not None:
        raise RuntimeError(f"来源库未就绪, 规则重跑留到下次 ({reason})")
    return sources


async def _unmatched_records(repo: Repository, lineage: LineageStore, sources: SourcesStore | None) -> set[int]:
    """第二层现行取值记的快照在来源库里找不到的, 与海报没认出来源的片."""
    sources = await _require_sources(sources)
    known = await sources.movie_snapshot_hashes()
    conn = await lineage.connection()
    async with conn.execute(
        f"SELECT DISTINCT number, payload_sha256, field = 'poster_urls' AND origin = 'unsourced' FROM {VALUES} "
        "WHERE superseded_by IS NULL AND (payload_sha256 IS NOT NULL OR origin = 'unsourced')"
    ) as cursor:
        found = {
            str(number)
            for number, sha, poster in await cursor.fetchall()
            if poster or (sha is not None and sha not in known)
        }
    return await _films_numbered(repo, found)


async def _unrecorded_origins(repo: Repository, lineage: LineageStore, sources: SourcesStore | None) -> set[int]:
    """第二层现行取值记的快照在来源库里找不到的, 与链接 / 站内编号没认出来源的片."""
    sources = await _require_sources(sources)
    known = await sources.movie_snapshot_hashes()
    conn = await lineage.connection()
    async with conn.execute(
        f"SELECT DISTINCT number, payload_sha256, field IN ('source_urls', 'external_ids') AND origin = 'unsourced' "
        f"FROM {VALUES} WHERE superseded_by IS NULL AND (payload_sha256 IS NOT NULL OR origin = 'unsourced')"
    ) as cursor:
        found = {
            str(number)
            for number, sha, link in await cursor.fetchall()
            if link or (sha is not None and sha not in known)
        }
    return await _films_numbered(repo, found)


async def _lost_links(repo: Repository, lineage: LineageStore, sources: SourcesStore | None) -> set[int]:
    """第二层记过、影片现值里没了的链接 / 站内编号, 而那个站只在来源库有快照 (``raw`` 里没有) 且现行快照仍给着它的片."""
    sources = await _require_sources(sources)
    conn = await lineage.connection()
    async with conn.execute(
        f"SELECT DISTINCT number, variant, field, item_group, value FROM {VALUES} "
        "WHERE superseded_by IS NOT NULL AND field IN ('source_urls', 'external_ids') AND item_group IS NOT NULL"
    ) as cursor:
        history: dict[str, list[tuple[str, str, str, object]]] = {}
        for number, variant, name, key, value in await cursor.fetchall():
            history.setdefault(str(number), []).append((str(variant or ""), str(name), str(key), json.loads(value)))
    live = await repo.live_metadata_ids()
    found: set[int] = set()
    for metadata_id, number in (await repo.get_metadata_numbers(sorted(live))).items():
        if number not in history or (meta := await repo.get_metadata(metadata_id)) is None:
            continue
        stored = {"source_urls": meta.source_urls or {}, "external_ids": meta.external_ids or {}}
        lost = [
            (name, key, value)
            for variant, name, key, value in history[number]
            if variant == (meta.variant or "") and key not in stored[name] and key not in (meta.raw or {})
        ]
        if not lost:
            continue
        by_number = len(await repo.list_metadata_by_number(number)) < 2
        versions = await sources.movie_snapshot_versions(metadata_id, number, by_number=by_number)
        if any(held_in_current(versions, *item) for item in lost):
            found.add(metadata_id)
    return found


async def _films_numbered(repo: Repository, found: Collection[str]) -> set[int]:
    """第二层按番号记, 换成没弃置的影片 id."""
    numbers = await repo.get_metadata_numbers(sorted(await repo.live_metadata_ids()))
    return {metadata_id for metadata_id, number in numbers.items() if number in found}


async def _duga_compared(repo: Repository, lineage: LineageStore, sources: SourcesStore | None) -> set[int]:
    """现行封面记录里比过 DUGA 图、且结论可能因比对规则改变的片: 换上了, 被判成不是同一张, 或图读不出没比成."""
    conn = await lineage.connection()
    async with conn.execute(
        f"SELECT DISTINCT number FROM {VALUES} WHERE superseded_by IS NULL AND field = 'thumb_urls' "
        "AND (instr(steps, ?) > 0 OR instr(steps, ?) > 0 OR instr(steps, ?) > 0)",
        (USED_NOTE, DIFFERENT_PICTURE_NOTE, UNREADABLE_NOTE),
    ) as cursor:
        found = {str(number) for (number,) in await cursor.fetchall()}
    return await _films_numbered(repo, found)


_UNUSABLE_MARKS = frozenset({"excluded", "held", "disputed", "demoted"})


def _has_edition_cover(special: bool, raw: Mapping[str, object]) -> bool:
    """快照里有没有版次与文件不同、身份没问题、带封面的片商官网快照 (会进 ``edition_covers``).

    文件的版次按 ``special`` (带特典版标签) 当特典版或普通版: 库里没存判定结果, 宁可多挑."""
    if not any(key.split(":", 1)[0] in EDITION_COVER_SITES for key in raw):
        return False
    snapshots: dict[str, MediaMetadata] = {}
    for key, snapshot in raw.items():
        if not isinstance(snapshot, Mapping):
            continue
        mark = snapshot.get(IDENTITY_MARK)
        if isinstance(mark, Mapping) and mark.get("state") in _UNUSABLE_MARKS:
            continue
        try:
            snapshots[key] = MediaMetadata.model_validate(dict(snapshot))
        except ValueError:
            continue
    snapshots = evidence_snapshots(snapshots)  # 只看网上来源
    kinds = snapshot_kinds(snapshots)
    if len(set(kinds.values())) < 2:
        return False  # 只有一种版次时没有快照被降级
    own = {EditionKind.SPECIAL} if special else {EditionKind.STANDARD, EditionKind.PACKAGING, EditionKind.REMASTER}
    return any(
        key.split(":", 1)[0] in EDITION_COVER_SITES and data.thumb_urls and kinds[key] not in own
        for key, data in snapshots.items()
    )


async def _edition_cover_films(repo: Repository, lineage: LineageStore, sources: SourcesStore | None) -> set[int]:
    """片商官网有版次与文件不同的封面的片: 那张封面现在可以拿来比对换图."""
    return {
        metadata_id
        async for metadata_id, tags, raw in repo.iter_live_raws()
        if _has_edition_cover(SPECIAL_EDITION_TAG in tags, raw)
    }


async def split_hd_cover_films(repo: Repository) -> tuple[set[int], set[int]]:
    """封面候选里同时有高清图床与 DMM 普通图的片 (高清大图取舍 ``cover_orient.hd_first`` 会动它们), 分两组:
    (高清候选都下载过、离线就能判的, 还有高清候选没下过、重跑时要联网下载才知道的).

    缓存里已有一部分高清图的算第二组: 常见的是只下过小尺寸的那张, 大的那张没下过 (现用是片商官网封面的片).
    现用封面 (首个网址) 已经是高清图、另外的高清候选还没下过的不挑: 高清图之间不改先后, 下了也换不掉.
    现用是高清图而高清候选都下过的照挑 (正面与 DMM 普通图不是同一幅的会换回普通图).
    现用是配信版、候选里有 DMM DVD 商品图的也挑 (正面不同的换回 DVD 封套), DVD 图没下过的归第二组."""
    films = [
        (metadata_id, http)
        async for metadata_id, urls in repo.iter_cover_urls()
        if hd_cover_group(http := [url for url in urls if url.startswith("http")], ()) is not None
        or any(map(is_hd_host, http))  # 现用已是高清图、别的都下过的要读缓存才知道
    ]
    cached = await repo.cached_resource_urls(
        [url for _, urls in films for url in urls if is_hd_host(url) or is_dmm_dvd(url)]
    )
    offline: set[int] = set()
    download: set[int] = set()
    for metadata_id, urls in films:
        match hd_cover_group(urls, cached):
            case "offline":
                offline.add(metadata_id)
            case "download":
                download.add(metadata_id)
    return offline, download


async def _hd_cover_films(repo: Repository, lineage: LineageStore, sources: SourcesStore | None) -> set[int]:
    """高清候选都下载过的那一组 (``split_hd_cover_films``)."""
    return (await split_hd_cover_films(repo))[0]


async def _hd_cover_download_films(repo: Repository, lineage: LineageStore, sources: SourcesStore | None) -> set[int]:
    """要联网下载高清候选才知道换不换的那一组: 单独一条登记, 不跑这一组就去掉那条登记."""
    return (await split_hd_cover_films(repo))[1]


def _has_mixed_edition_stills(raw: Mapping[str, object]) -> bool:
    """剧照的几组快照版次不全相同 (有的会让位)."""
    snapshots: dict[str, MediaMetadata] = {}
    for key, snapshot in raw.items():
        if isinstance(snapshot, Mapping):
            try:
                snapshots[key] = MediaMetadata.model_validate(dict(snapshot))
            except ValueError:
                continue
    kinds = snapshot_kinds(evidence_snapshots(snapshots))
    return len({kind for key, kind in kinds.items() if snapshots[key].extrafanart}) > 1


async def _mixed_edition_stills(repo: Repository, lineage: LineageStore, sources: SourcesStore | None) -> set[int]:
    """各组剧照版次不一的片: 版次与文件不同的那组现在排到最后."""
    return {metadata_id async for metadata_id, _, raw in repo.iter_live_raws() if _has_mixed_edition_stills(raw)}


async def _nfo_sourced_tags(repo: Repository, lineage: LineageStore, sources: SourcesStore | None) -> set[int]:
    """库里的标签取自旧 NFO 的片 (旧 NFO 的标签现在一概不用, 这些值要撤下)."""
    return await repo.metadata_ids_sourced_from(str(SiteName.LOCAL_NFO), str(MetadataField.TAGS))


async def _bare_host_images(repo: Repository, lineage: LineageStore, sources: SourcesStore | None) -> set[int]:
    """图片字段里有只有图床根地址的网址的片."""
    return {metadata_id async for metadata_id, urls in repo.iter_image_urls() if any(map(is_bare_host, urls))}


async def _coverless_films(repo: Repository, lineage: LineageStore, sources: SourcesStore | None) -> set[int]:
    """封套与海报都空、来源快照里却有封面网址的片: 整部片只有竖图的, 补封面回合现在保留大竖图作海报."""
    return {
        metadata_id
        for metadata_id, raw in await repo.coverless_raws()
        if any(isinstance(snap, Mapping) and snap.get("thumb_urls") for snap in raw.values())
    }


async def _sample_jacket_films(repo: Repository, lineage: LineageStore, sources: SourcesStore | None) -> set[int]:
    """(fork, Q625) 封套空着、有 DMM 剧照首张的片: 首张是不是本片封套要看图 (``cover_orient.sample_jacket``), 重算时按缓存判."""
    return {metadata_id for metadata_id, stills in await repo.coverless_stills() if first_samples(stills)}


async def _duga_coverless_films(repo: Repository, lineage: LineageStore, sources: SourcesStore | None) -> set[int]:
    """(fork, Q46) 封套空着、快照里有 DUGA 封面的片: 能不能用要与竖版封面比正面, 重算时判."""
    return {metadata_id for metadata_id, raw in await repo.coverless_jacket_raws() if duga_covers(raw)}


async def _legacy_marked_films(repo: Repository, lineage: LineageStore, sources: SourcesStore | None) -> set[int]:
    """有快照带没记理由的旧身份标记 (``identity.is_legacy_mark``) 的片."""
    return {
        metadata_id
        async for metadata_id, raw in repo.iter_identity_marked_raws()
        if any(isinstance(snap, Mapping) and is_legacy_mark(snap.get(IDENTITY_MARK)) for snap in raw.values())
    }


async def _rerun_gap_films(repo: Repository, lineage: LineageStore, sources: SourcesStore | None) -> set[int]:
    """素人百科现行快照存了两页以上原页的片 (重新解析要合并), 与现行重算结果还是「有差异」的片 (自动采用条件改了),
    与演员页作品表列了、名单里没有或只凭资料页补进那位演员的片 (演员页共演者补取过)."""
    sources = await _require_sources(sources)
    pages = await sources.multi_page_movie_snapshots("sougouwiki_film")
    merged = {metadata_id for metadata_id, _ in pages if metadata_id is not None}
    merged |= await _films_numbered(repo, {number for metadata_id, number in pages if metadata_id is None})
    listed = set().union(*(await repo.sougouwiki_page_gaps()).values())  # 补取过演员页共演者的那些片
    # 结果表、快照里还留着已弃置的片: 重算不碰它们, 挑进来登记永远记不完
    return (merged | listed | await differs_movie_ids(lineage)) & set(await repo.live_metadata_ids())


def _unmask_changed(rows: Sequence[tuple[int, str, Sequence[Mapping[str, object]]]], lexicon: Lexicon) -> set[int]:
    found: set[int] = set()
    for metadata_id, original, spans in rows:
        if metadata_id in found:
            continue
        for span in spans:
            options = span.get("options")
            unseen_single = span.get("reason") == UNSEEN_REASON and isinstance(options, list) and len(options) == 1
            young = "幼" in str(span.get("fill") or "") and span.get("method") in ("lexicon", "context", "rule")
            only_young = options == ["幼"] and span.get("status") == "review"
            if span.get("reason") == UNRECOGNIZED_UNKNOWN or unseen_single or young or only_young:
                found.add(metadata_id)
                break
        else:
            if new_rules_touch(original, lexicon):
                found.add(metadata_id)
    return found


async def _unmask_review_films(repo: Repository, lineage: LineageStore, sources: SourcesStore | None) -> set[int]:
    """现行打码还原记录里有旧的「没有能填的词」保留项、单一候选的「全库没见过」待审项 (现在要问模型)、按词表填的「幼」(#454 当时改成保留打码, 已由 ``unmask-school-restore`` 撤回) 的片, 与原文里有
    切开打码段、新增的词、跨段填词能对上的打码处的片."""
    rows = await repo.list_unmask_originals()
    return await asyncio.to_thread(_unmask_changed, rows, load_lexicon())


def _askable_films(rows: Sequence[tuple[int, str, Sequence[Mapping[str, object]]]], min_fill: float) -> set[int]:
    return {
        metadata_id
        for metadata_id, _original, spans in rows
        if any(askable(UnmaskSpan.model_validate(span), min_fill) for span in spans)
    }


async def _unmask_scored_films(repo: Repository, lineage: LineageStore, sources: SourcesStore | None) -> set[int]:
    """现行打码还原记录里有要问模型的待审处的片 (按各候选把握度重新定; 已填的处只有更高的把握度才换, 不用挑)."""
    rows = await repo.list_unmask_originals()
    return await asyncio.to_thread(_askable_films, rows, unmask_settings().min_fill_confidence)


def _school_kept(rows: Sequence[tuple[int, str, Sequence[Mapping[str, object]]]]) -> set[int]:
    found: set[int] = set()
    for metadata_id, _original, spans in rows:
        for span in spans:
            options = span.get("options")
            unseen_single = (
                span.get("status") == "review"
                and span.get("reason") == UNSEEN_REASON
                and isinstance(options, list)
                and len(options) == 1
            )
            if span.get("reason") == UNRECOGNIZED_SCHOOL or unseen_single:
                found.add(metadata_id)
                break
    return found


_REFERENCE_METHODS = ("lexicon", "context", "rule", "evidence")


def _reference_filled(rows: Sequence[tuple[int, str, Sequence[Mapping[str, object]]]]) -> set[int]:
    return {
        metadata_id
        for metadata_id, _original, spans in rows
        if any(span.get("status") == "applied" and span.get("method") in _REFERENCE_METHODS for span in spans)
    }


async def _unmask_reference_films(repo: Repository, lineage: LineageStore, sources: SourcesStore | None) -> set[int]:
    """(Q406) 现行打码还原记录里有按词表唯一 / 上下文 / 规则 / 同片证据直接填的处的片 (现在只作参考交大模型判)."""
    rows = await repo.list_unmask_originals()
    return await asyncio.to_thread(_reference_filled, rows)


def _keep_open_films(rows: Sequence[tuple[int, str, Sequence[Mapping[str, object]]]], min_fill: float) -> set[int]:
    found: set[int] = set()
    for metadata_id, _original, spans in rows:
        parsed = (UnmaskSpan.model_validate(span) for span in spans)
        if any(keeps_open(span, min_fill) and askable(span, min_fill) for span in parsed):
            found.add(metadata_id)
    return found


async def _unmask_keep_films(repo: Repository, lineage: LineageStore, sources: SourcesStore | None) -> set[int]:
    """(Q568) 现行打码还原记录里有没有可用候选的待审处的片: 没有任何候选、词表只给出盖不住紧挨汉字的一个候选、模型已把候选都否掉
    (现在交大模型问是不是审查打码)."""
    rows = await repo.list_unmask_originals()
    return await asyncio.to_thread(_keep_open_films, rows, unmask_settings().min_fill_confidence)


def _never_asked_films(rows: Sequence[tuple[int, str, Sequence[Mapping[str, object]]]]) -> set[int]:
    return {
        metadata_id
        for metadata_id, _original, spans in rows
        if any(
            span.get("status") == UnmaskStatus.REVIEW.value
            and span.get("reason") == UNRECOGNIZED_PENDING
            and not span.get("options")
            and not span.get("sources")
            and not span.get("scores")
            for span in spans
        )
    }


async def _unmask_pending_films(repo: Repository, lineage: LineageStore, sources: SourcesStore | None) -> set[int]:
    """(Q406 追加) 现行打码还原记录里停着「判不出」待审处的片: 没有候选、没有来源写法、模型从没打过分 (清单 A-32, 装后交大模型重算)."""
    rows = await repo.list_unmask_originals()
    return await asyncio.to_thread(_never_asked_films, rows)


_NO_WORD_REASONS = frozenset(
    {
        UNRECOGNIZED_GENERIC,
        UNRECOGNIZED_LATIN,
        UNRECOGNIZED_MARKS,
        UNRECOGNIZED_NAME,
        UNRECOGNIZED_PENDING,
        UNRECOGNIZED_PLACE,
        UNRECOGNIZED_UNKNOWN,
        UNRECOGNIZED_COUNT,
    }
)
"""词表里没有能填的词、也没有等长来源明文的 ● (``unmask._unrecognized`` 记的理由)."""


async def _unmask_unequal_films(repo: Repository, lineage: LineageStore, sources: SourcesStore | None) -> set[int]:
    """(Q524) 现行打码还原记录里有词表没词可填、也没有等长来源明文的 ● (当泛指占位保留或判不出待审), 按库里快照重判后
    同片别的来源在这处写了字数不同的明文的片 (现在进审核)."""
    rows = await repo.list_unmask_originals()
    candidates = {
        metadata_id
        for metadata_id, _original, spans in rows
        if any(span.get("reason") in _NO_WORD_REASONS and set(str(span.get("masked") or "")) == {"●"} for span in spans)
    }
    lexicon = load_lexicon()
    options = UnmaskOptions()
    found: set[int] = set()
    records = await repo.list_unmask_records_map(sorted(candidates))
    for metadata_id in sorted(candidates):
        meta = await repo.get_metadata(metadata_id)
        if meta is None:
            continue
        for record in records.get(metadata_id, []):
            if record.field is MetadataField.TAGS:
                continue
            own = (meta.field_sources or {}).get(str(record.field))
            _, spans = unmask_value(record.original, meta.raw or {}, record.field, own, options, lexicon=lexicon)
            if any(span.reason == UNEQUAL_SOURCE_REASON for span in spans):
                found.add(metadata_id)
                break
    return found


async def _unmask_official_series_films(
    repo: Repository, lineage: LineageStore, sources: SourcesStore | None
) -> set[int]:
    """(Q524) 系列名的打码还原记录里还没填上、按库里快照与系列目录重判能取官方系列名的片."""
    rows = await repo.list_unmask_originals()
    candidates = {
        metadata_id
        for metadata_id, _original, spans in rows
        if any(
            span.get("status") != UnmaskStatus.APPLIED.value and set(str(span.get("masked") or "")) == {"●"}
            for span in spans
        )
    }
    options = UnmaskOptions()
    lexicon = load_lexicon()
    found: set[int] = set()
    records = await repo.list_unmask_records_map(sorted(candidates))
    for metadata_id in sorted(candidates):
        series = [r for r in records.get(metadata_id, []) if r.field is MetadataField.SERIES]
        meta = await repo.get_metadata(metadata_id) if series else None
        if meta is None:
            continue
        dmm_series_id = dmm_series_id_of(meta.raw or {})
        catalog = await repo.series_catalog_mgstage_name(dmm_series_id) if dmm_series_id else ""
        for record in series:
            own = (meta.field_sources or {}).get(str(record.field))
            _, spans = unmask_value(
                record.original, meta.raw or {}, record.field, own, options, lexicon=lexicon, catalog_name=catalog
            )
            if any(span.reason in SERIES_NAME_REASONS for span in spans):
                found.add(metadata_id)
    return found


def _single_archive_tags(rows: Sequence[Mapping[str, object]]) -> bool:
    return any(
        item.get("status") == "applied" and item.get("grade") == "archive_single" and not item.get("manual")
        for item in rows
    )


async def _single_archive_tag_films(repo: Repository, lineage: LineageStore, sources: SourcesStore | None) -> set[int]:
    """(Q500) 现行补回类别记录里有只凭一个第三方收录站补上的类别的片 (现在不补, 记待审)."""
    rows = await repo.list_unmask_span_rows(tags=True)
    found = {row.metadata_id for row in rows if _single_archive_tags(row.spans)}
    return found & set(await repo.live_metadata_ids())


async def _unmask_school_films(repo: Repository, lineage: LineageStore, sources: SourcesStore | None) -> set[int]:
    """现行打码还原记录里有「涉及学段、年龄或长相的字, 保留打码」的处 (现在照常还原), 或单一候选的「全库没见过」待审处
    (其中涉及这类字的以前不问模型, 现在问) 的片."""
    rows = await repo.list_unmask_originals()
    return await asyncio.to_thread(_school_kept, rows)


async def _single_source_films(repo: Repository, lineage: LineageStore, sources: SourcesStore | None) -> set[int]:
    """(fork) 有单一来源待审的共演、或有人只凭单一来源加资料 / 作品表补进名单的片."""
    return await repo.single_source_judged_film_ids()


async def _wiki_listed_films(repo: Repository, lineage: LineageStore, sources: SourcesStore | None) -> set[int]:
    """(fork) 有人按「素人百科列了她」补进名单的片."""
    rows, _total = await repo.list_costar_rows(status=CostarStatus.ADOPTED, offset=0, limit=1_000_000)
    return {row.record.metadata_id for row in rows if row.record.reason == CostarReason.WIKI_LISTED}


async def _two_group_single_films(repo: Repository, lineage: LineageStore, sources: SourcesStore | None) -> set[int]:
    """(fork) 有两位以上只有一个站点组列了的共演、且不是同一个站点组的片."""
    rows, _total = await repo.list_costar_rows(status=None, offset=0, limit=1_000_000)
    groups: dict[int, list[str]] = {}
    for row in rows:
        if len(row.record.groups or []) == 1:
            groups.setdefault(row.record.metadata_id, []).append(row.record.groups[0])
    return {metadata_id for metadata_id, found in groups.items() if len(set(found)) > 1}


async def _romaji_credit_films(repo: Repository, lineage: LineageStore, sources: SourcesStore | None) -> set[int]:
    """(fork) 有罗马字单名的署名被换掉 (结案) 过的片: 重算时名单仍不能换回单名. 已结案的行本身不改 (``db.repos.costars._kept_rows``)."""
    rows, _total = await repo.list_costar_rows(status=CostarStatus.WITHDRAWN, offset=0, limit=1_000_000)
    return {
        row.record.metadata_id
        for row in rows
        if row.record.reason == CostarReason.UNVERIFIED_CREDIT
        and row.record.name.isascii()
        and len(row.record.name.split()) == 1
    }


async def _mgstage_films(repo: Repository, lineage: LineageStore, sources: SourcesStore | None) -> set[int]:
    """有 MGSTAGE 页快照 (含网页存档) 的片: 只有它们可能是 MGSTAGE 版本."""
    return {
        metadata_id
        async for metadata_id, _tags, raw in repo.iter_live_raws()
        if any(key.split(":", 1)[0] in MGS_RUNTIME_SITES for key in raw)
    }


async def _single_page_films(repo: Repository, lineage: LineageStore, sources: SourcesStore | None) -> set[int]:
    """(fork, Q296 / Q324) 有人只凭本人资料页一个独立来源补进名单的片."""
    return await repo.single_page_added_film_ids()


async def _disc_before_streaming_films(
    repo: Repository, lineage: LineageStore, sources: SourcesStore | None
) -> set[int]:
    """快照里有「只有实体发售日的站」比「只有配信日的站」早 180 天以上的片: 只有它们的日期核对结论会变."""
    found: set[int] = set()
    async for metadata_id, _tags, raw in repo.iter_live_raws():
        items: list[tuple[str, MediaMetadata | None]] = []
        for key, snapshot in raw.items():
            try:
                items.append((key.split(":", 1)[0], MediaMetadata(**snapshot)))
            except TypeError, ValueError:
                continue
        if disc_date_relaxed(build_views(items)):
            found.add(metadata_id)
    return found


async def _catalog_dvd_missed(repo: Repository, lineage: LineageStore, sources: SourcesStore | None) -> set[int]:
    """DMM 最近一次没搜到、系列清单里有它的 DVD 商品编号的片: 现在能按编号直接开详情页, 补抓会有结果."""
    sources = await _require_sources(sources)
    listed = await repo.catalog_mono_numbers()
    missed = {number.upper() for _, number in await sources.latest_missed("dmm")}
    return await _films_numbered(repo, missed & listed)


async def _void_marked_films(repo: Repository, lineage: LineageStore, sources: SourcesStore | None) -> set[int]:
    """有主站排除 / 搁置标记按现行规则已不再判为不同片的片."""
    return {metadata_id async for metadata_id, _tags, raw in repo.iter_live_raws() if void_rule_marks(raw)}


async def _catalog_cover_missed(repo: Repository, lineage: LineageStore, sources: SourcesStore | None) -> set[int]:
    """DMM 最近一次没搜到、系列清单封面文件夹编号与商品编号不同的片."""
    sources = await _require_sources(sources)
    listed = await repo.catalog_mono_cover_numbers()
    missed = {number.upper() for _, number in await sources.latest_missed("dmm")}
    return await _films_numbered(repo, missed & listed)


async def _rescue_reissue_films(repo: Repository, lineage: LineageStore, sources: SourcesStore | None) -> set[int]:
    """(fork, Q316) 有快照按兜底日期冲突 (``rescue_conflict``) 排除着、而按现行兜底口径它是其余各站主群那部片再贩页 (``reissue_page_of_main``) 的片."""
    found: set[int] = set()
    async for metadata_id, raw in repo.iter_identity_marked_raws():
        marked: set[str] = set()
        items: list[tuple[str, MediaMetadata | None]] = []
        for key, snapshot in raw.items():
            site = key.split(":", 1)[0]
            if site == SiteName.LOCAL_NFO or not isinstance(snapshot, Mapping):
                continue
            mark = snapshot.get(IDENTITY_MARK)
            if isinstance(mark, Mapping) and mark.get("reason") == str(RescueReason.CONFLICT):
                marked.add(site)
            try:
                items.append((site, MediaMetadata(**{k: v for k, v in snapshot.items() if k != IDENTITY_MARK})))
            except TypeError, ValueError:
                continue
        views = build_views(items) if marked else []
        for view in (v for v in views if v.site in marked):
            others = [v for v in views if v.site != view.site]
            judged = judge_sites(others)
            main = [v for v in others if v.site in judged.main and v.site not in judged.reissue]
            if reissue_page_of_main(view, main):
                found.add(metadata_id)
    return found


async def _noted_results(lineage: LineageStore, note: str) -> set[int]:
    """现行重算结果是「有差异」且备注里有 ``note`` 的片."""
    conn = await lineage.connection()
    async with conn.execute("SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?", (RESULTS,)) as cursor:
        if await cursor.fetchone() is None:
            return set()
    async with conn.execute(
        f"SELECT metadata_id FROM {RESULTS} WHERE superseded_at IS NULL AND status = 'differs' AND instr(note, ?) > 0",
        (note,),
    ) as cursor:
        return {int(metadata_id) for (metadata_id,) in await cursor.fetchall()}


async def _stuck_identity_marks(repo: Repository, lineage: LineageStore, sources: SourcesStore | None) -> set[int]:
    """现行重算结果因「快照身份标记仍没改」挂着「有差异」的片 (``recompute_settle.unresolved_reasons`` 写的备注)."""
    return await _noted_results(lineage, "快照身份标记仍没改") & set(await repo.live_metadata_ids())


async def _image_waiting(repo: Repository, lineage: LineageStore, sources: SourcesStore | None) -> set[int]:
    """现行重算结果还记着「等重做图片」的片."""
    return await _noted_results(lineage, "等重做图片") & set(await repo.live_metadata_ids())


async def _voided_plot_films(repo: Repository, lineage: LineageStore, sources: SourcesStore | None) -> set[int]:
    """库里简介能证明是按作废的打码还原文本译的片 (同 ``ScrapeHandler._keep_existing_plot`` 的判法).

    启动时跑: 先只比还原文本变没变, 变了的才读译文记录与别名."""
    voided = await repo.list_voided_unmask(MetadataField.PLOT)
    current = await repo.current_unmask_restored(MetadataField.PLOT)
    live = set(await repo.live_metadata_ids())
    found: set[int] = set()
    for metadata_id, olds in voided.items():
        now = current.get(metadata_id)
        if metadata_id not in live or (now is not None and all(old == now for old in olds)):
            continue
        meta = await repo.get_metadata(metadata_id)
        if meta is None or not meta.plot:
            continue
        text = now
        if text is None:
            source = (meta.field_sources or {}).get(str(MetadataField.PLOT), "").split(",")[0]
            text = ((meta.raw or {}).get(source) or {}).get("plot")
        if not text or all(old == text for old in olds):
            continue
        rows = await lineage.rows(TRANSLATIONS, {"number": meta.number, "variant": meta.variant or ""})
        outputs = {
            str(row["input_sha256"]): str(row["output"] or "")
            for row in rows
            if row["field"] == str(MetadataField.PLOT)
        }
        if not outputs:
            continue
        actors = await repo.get_actors_by_names(meta.actors)
        others = await repo.get_actor_aliases_map([a.id for a in actors if a.id is not None])
        aliases = [name for names in others.values() for name in names]
        required, optional, _ = film_terms(meta.actors, meta.directors, aliases, [], text)
        if made_from_voided_text(meta.plot, text, olds, outputs, required, optional):
            found.add(metadata_id)
    return found


async def _echoed_translation_films(repo: Repository, lineage: LineageStore, sources: SourcesStore | None) -> set[int]:
    """(fork, Q480) 标题或简介是模型原样吐回的带假名原文的片.

    两种依据: 现行译文记录的译文与送去的原文一字不差; 库里的简介 (标题只看有过标题译文记录的片, 不译标题的库里标题本来就是原文)
    去掉空白与标点后与某站快照的原文一样."""
    echoed: set[int] = set()
    titled: set[int] = set()
    for row in await lineage.rows(TRANSLATIONS):
        field, metadata_id = str(row["field"]), row["metadata_id"]
        if metadata_id is None or field not in (str(MetadataField.TITLE), str(MetadataField.PLOT)):
            continue
        if field == str(MetadataField.TITLE):
            titled.add(int(metadata_id))
        output = str(row["output"] or "")
        if (
            row["input_sha256"] == row["output_sha256"]
            and echoes_source(output, output)
            and not is_chinese_with_kana(output)  # 原文本来就是中文: 原样返回是对的
        ):
            echoed.add(int(metadata_id))
    live: set[int] = set()
    async for metadata_id, title, plot, raw in repo.iter_live_texts():
        live.add(metadata_id)
        # 不译简介 (翻译关着、简介不在翻译字段里、或简介要日文) 的库里, 简介与原文相同本来就对
        llm = llm_settings()
        translated = llm.enabled and MetadataField.PLOT in llm.translate_fields
        plot_target = scraping_settings().field_language.get(MetadataField.PLOT)
        values = [("plot", plot)] if translated and plot_target not in (None, Language.JP) else []
        values += [("title", title)] if metadata_id in titled else []
        for key, value in values:
            texts = (snap.get(key) for snap in raw.values() if isinstance(snap, Mapping))
            if value and any(
                echoes_source(value, text) or echoes_source(value, strip_promo_boilerplate(text) or "")
                for text in texts
                if isinstance(text, str) and not is_chinese_with_kana(text)
            ):
                echoed.add(metadata_id)
    return echoed & live


_SPLIT_SLACK = 10
"""存的时候「错号（正号）」拆成两个番号, 被旧上限截断的表会多出几条 (实测最多 2)."""


async def _truncated_sougouwiki(repo: Repository, actor_ids: Sequence[int]) -> set[int]:
    """停在旧上限的 (拆番号可能多出几条); 现行上限 (1000) 截断的长表不算."""
    found = await repo.actors_with_truncated_films(
        actor_ids, ["sougouwiki"], OLD_FILM_LIST_CAP, upto=OLD_FILM_LIST_CAP + _SPLIT_SLACK
    )
    return set(found)


async def _truncated_films(repo: Repository, actor_ids: Sequence[int]) -> set[int]:
    return set(await repo.actors_with_truncated_films(actor_ids, ["sougouwiki", "avwiki_perfect"], OLD_FILM_LIST_CAP))


async def _unread_costar_pages(repo: Repository, actor_ids: Sequence[int]) -> set[int]:
    """(fork) 资料页补人要看页面写的共演者: 用得上她页面的 (``sougouwiki_page_gaps``) 而快照没解析过共演者的."""
    gaps = await repo.sougouwiki_page_gaps()
    return await repo.actors_with_unread_film_costars([i for i in actor_ids if i in gaps])


async def _undated_film_pages(repo: Repository, actor_ids: Sequence[int]) -> set[int]:
    return set(await repo.actors_with_undated_film_pages(actor_ids, sites=("sougouwiki",)))


_NUMBERS_ONLY_SITES = ("javdb", "avbase")


async def _numbers_only_additions(repo: Repository, actor_ids: Sequence[int]) -> set[int]:
    return await repo.actors_with_numbers_only_additions(actor_ids, _NUMBERS_ONLY_SITES)


async def _page_entry_films(repo: Repository, lineage: LineageStore, sources: SourcesStore | None) -> set[int]:
    return await repo.films_added_by_pages()


async def _outdated_own_rows(repo: Repository, actor_ids: Sequence[int]) -> set[int]:
    return await repo.actors_with_outdated_own_rows(actor_ids)


async def _held_pages_with_works(repo: Repository, actor_ids: Sequence[int]) -> set[int]:
    """(fork) 单一来源口径改了的只会改到这些演员: 有作品表的资料页还在待审; 或以前凭单一来源采用过 / 凭标题零重合判过不是同一人."""
    found: set[int] = set()
    for actor_id in actor_ids:
        records = await repo.list_actor_identity_records(actor_id)
        if any(
            (r.status == SiteStatus.HELD and r.listed_films > 0)
            or "唯一的信息来源" in r.reason
            or "部影片一部都对不上: 不是同一人" in r.reason
            for r in records
        ):
            found.add(actor_id)
    return found


async def _changed_minnano_overviews(repo: Repository, actor_ids: Sequence[int]) -> set[int]:
    """(fork) 留存的 minnano 演员页按现行规则取出的简介与库里快照记的不同的; 或库里正用着不成介绍的 minnano 简介的."""
    await _require_work_index()
    found: set[int] = set()
    for actor in await repo.get_actors(actor_ids):
        if actor.id is None:
            continue
        # 库里正用着不成介绍的简介: 不需要原页就能判
        if actor.field_sources.get("overview") == SiteName.MINNANO.value and is_thin_overview(actor.overview):
            found.add(actor.id)
            continue
        snapshot = (actor.raw or {}).get(SiteName.MINNANO.value)
        if not isinstance(snapshot, dict):
            continue
        if (page := await stored_minnano_page(actor.id, actor.raw)) is None:
            continue
        now = parse_minnano_overview(Selector(text=page))
        if normalize_long_text(now) != normalize_long_text(snapshot.get("overview")):
            found.add(actor.id)
    return found


async def _factless_minnano_overviews(repo: Repository, actor_ids: Sequence[int]) -> set[int]:
    """(fork) 正用着 minnano 简介的演员里, 这段简介不含经历事实, 或 minnano 页现在取出的文字与库里快照记的不同的."""
    await _require_work_index()
    found: set[int] = set()
    for actor in await repo.get_actors(actor_ids):
        if actor.id is None or actor.field_sources.get("overview") != SiteName.MINNANO.value:
            continue
        if not has_facts(actor.overview):
            found.add(actor.id)
            continue
        snapshot = (actor.raw or {}).get(SiteName.MINNANO.value)
        if not isinstance(snapshot, dict) or (page := await stored_minnano_page(actor.id, actor.raw)) is None:
            continue
        now = parse_minnano_overview(Selector(text=page))
        if normalize_long_text(now) != normalize_long_text(snapshot.get("overview")):
            found.add(actor.id)
    return found


async def _figures_only_overviews(repo: Repository, actor_ids: Sequence[int]) -> set[int]:
    """(fork) 库里简介或某个快照的简介只有名字、身高三围、日期的."""
    found: set[int] = set()
    for actor in await repo.get_actors(actor_ids):
        texts = [actor.overview, *(s.get("overview") for s in (actor.raw or {}).values() if isinstance(s, dict))]
        if actor.id is not None and any(isinstance(text, str) and figures_only(text) for text in texts):
            found.add(actor.id)
    return found


async def _lone_new_year_birthdays(repo: Repository, actor_ids: Sequence[int]) -> set[int]:
    """(fork) 某个站单独写着 1 月 1 日, 库内生日是它、只有年份或为空的. 与运行时 (``demote_birthdays``) 一样只看可用的页:
    身份核对没采用的 (``FOREIGN`` / ``HELD`` 等) 页面不算."""
    wanted = set(actor_ids)
    unused: dict[int, set[str]] = {}
    for row in await repo.list_actor_identity_records():
        if row.actor_id in wanted and row.status != SiteStatus.ACCEPTED:
            unused.setdefault(row.actor_id, set()).add(row.site)
    found: set[int] = set()
    for actor in await repo.get_actors(actor_ids):
        skipped = unused.get(actor.id or 0, set())
        given = {site: day for site, day in page_birthdays(actor.raw).items() if site not in skipped}
        lone = lone_new_year(given, source_group)
        kept = actor.birthday or ""
        if actor.id is not None and lone and (kept in lone.values() or date_precision(kept) != "day"):
            found.add(actor.id)
    return found


async def _alias_pages(repo: Repository, actor_ids: Sequence[int]) -> set[int]:
    notices = await repo.actors_with_overview_notices(actor_ids)  # 同一条登记: 简介要按现行清理重出
    return await repo.actors_with_fillable_alias_pages(actor_ids) | notices


async def _shared_placeholder_birthdays(repo: Repository, actor_ids: Sequence[int]) -> set[int]:
    """(fork) 有资料页写着「本站没认出、别站认出」是占位的完整日期的: 只有这种日期原来起过的作用变了."""
    entries, _ = await repo.list_birthday_placeholders()
    table = table_from_entries([e for e in entries if e.kind != "none"])
    if not table:
        return set()

    def newly(site: str, day: str) -> bool:
        real = days_apart(day, day) is not None
        return real and table.demote(site, day) == day and table.unwitnessed(site, day)

    given = await repo.collect_actor_site_birthdays()
    return {
        actor_id
        for actor_id in actor_ids
        if any(site not in PASSIVE_SITES and newly(site, day) for site, day in given.get(actor_id, {}).items())
    }


async def _used_pages(repo: Repository, actor_ids: Sequence[int]) -> AsyncIterator[tuple[Actor, dict[str, dict]]]:
    """(fork) ``(演员, 站点 -> 资料页原始快照)``; 身份核对没采用的页面不在内."""
    unused = {
        (row.actor_id, row.site)
        for row in await repo.list_actor_identity_records()
        if row.status != SiteStatus.ACCEPTED
    }
    for actor in await repo.get_actors(actor_ids):
        pages = {
            site: page
            for site, page in (actor.raw or {}).items()
            if isinstance(page, dict) and (actor.id, site) not in unused
        }
        yield actor, pages


async def _early_day_birthdays(repo: Repository, actor_ids: Sequence[int]) -> set[int]:
    """(fork) 现生日只有常早一天的站写, 后一天有别的站写."""
    found: set[int] = set()
    async for actor, pages in _used_pages(repo, actor_ids):
        now = str(actor.birthday or "")[:10]
        if days_apart(now, now) is None:
            continue
        written: dict[str, set[str]] = {}
        for site, page in pages.items():
            written.setdefault(str(page.get("birthday") or "")[:10], set()).add(site)
        later = (date.fromisoformat(now) + timedelta(days=1)).isoformat()
        early = written.get(now, set())
        if early and early <= EARLY_DAY_SITES and written.get(later, set()) - EARLY_DAY_SITES:
            assert actor.id is not None
            found.add(actor.id)
    return found


async def _pieced_measurements(repo: Repository, actor_ids: Sequence[int]) -> set[int]:
    """(fork) 现三围不是任何一个资料页写的整套, 而有资料页三项齐全."""
    names = ("bust", "waist", "hip")
    found: set[int] = set()
    async for actor, pages in _used_pages(repo, actor_ids):
        now = (actor.bust, actor.waist, actor.hip)
        sets = [tuple(page.get(name) for name in names) for page in pages.values()]
        complete = [values for values in sets if all(values)]
        if all(now) and complete and now not in complete:
            assert actor.id is not None
            found.add(actor.id)
    return found


async def _contested_ids(repo: Repository, actor_ids: Sequence[int]) -> set[int]:
    return await repo.actors_with_contested_ids()


async def _namesake_voted(repo: Repository) -> Callable[[Actor], Awaitable[bool]]:
    """(fork) 判一位演员和名字极像的另一位之间有没有单人片署名票 (任一方向); 先按展示名挑, 只读这些人的影片."""
    lookalikes = lookalike_ids(await repo.list_actor_display_names())
    votes: dict[int, dict[str, list[NamesakeVote]]] = {}

    async def credited(person: Actor) -> dict[str, list[NamesakeVote]]:
        assert person.id is not None
        if person.id not in votes:
            votes[person.id] = await namesake_votes(repo, person)
        return votes[person.id]

    async def has_votes(person: Actor) -> bool:
        for other_id in sorted(lookalikes.get(person.id or 0, ())):
            other = await repo.get_actor(other_id)
            if other is not None and (other.name in await credited(person) or person.name in await credited(other)):
                return True
        return False

    return has_votes


async def _namesake_pages_and_credits(repo: Repository, actor_ids: Sequence[int]) -> set[int]:
    """两类: 采用着可能是同艺名另一个人的页面的 (无作品证据, 名字与生日对不上; 身材不看, 占位生日不扣: 宁可多选几位);
    和名字极像的另一位之间有单人片署名票的 (先按展示名挑, 只读这些人的影片)."""
    wanted = set(actor_ids)
    adopted: dict[int, dict[str, str]] = {}
    for row in await repo.list_actor_identity_records():
        if row.actor_id in wanted and row.status == SiteStatus.ACCEPTED:
            adopted.setdefault(row.actor_id, {})[row.site] = row.evidence
    has_votes = await _namesake_voted(repo)
    found: set[int] = set()
    for actor_id in actor_ids:
        actor = await repo.get_actor(actor_id)
        if actor is None:
            continue
        pages: dict[str, ActorMetadata] = {}
        for site in adopted.get(actor_id, {}):
            try:
                pages[site] = ActorMetadata.model_validate((actor.raw or {}).get(site))
            except ValueError:
                continue
        evidence = adopted.get(actor_id, {})
        verified = {site: meta for site, meta in pages.items() if evidence[site] == Evidence.CONFIRMED}
        days = backed_birthdays(verified, lambda site, day: False)
        if any(
            evidence[site] == Evidence.NONE
            and meta.birthday
            and any(is_other_birthday(meta.birthday, day) for day in days)
            and is_unnamed_page(meta, actor.name, verified.values())
            for site, meta in pages.items()
        ) or await has_votes(actor):
            found.add(actor_id)
    return found


async def _page_id_owners(repo: Repository, actor_ids: Sequence[int]) -> set[int]:
    """(fork) 靠编号链采用的页面名字与生日都对不上的演员 (占位生日不扣: 宁可多选几位)."""
    wanted = set(actor_ids)
    records: dict[int, dict[str, tuple[str, Mapping[str, object]]]] = {}
    for row in await repo.list_actor_identity_records():
        if row.actor_id in wanted and row.status == SiteStatus.ACCEPTED:
            records.setdefault(row.actor_id, {})[row.site] = (row.evidence, row.detail or {})
    found: set[int] = set()
    for actor_id, sites in records.items():
        chained = [site for site, (_, detail) in sites.items() if detail.get("chain") == ChainKind.PAGE_ID]
        if not chained or (actor := await repo.get_actor(actor_id)) is None:
            continue
        pages: dict[str, ActorMetadata] = {}
        for site in sites:
            try:
                pages[site] = ActorMetadata.model_validate((actor.raw or {}).get(site))
            except ValueError:
                continue
        verified = {
            site: meta
            for site, meta in pages.items()
            if sites[site][0] == Evidence.CONFIRMED and "chain" not in sites[site][1]
        }
        own = identity_key(actor.name)
        adopted = [m for s, m in pages.items() if s in verified or (m.name and identity_key(m.name) == own)]
        days = backed_birthdays(verified, lambda site, day: False)
        if any(site in pages and other_owner_birthday(pages[site], actor.name, adopted, days) for site in chained):
            found.add(actor_id)
    return found


async def _namesake_merge_and_label_alias(repo: Repository, actor_ids: Sequence[int]) -> set[int]:
    """(fork) 两类: 单人片署名互相写错的两方; 展示名正是 avbase 判定的厂牌化名的."""
    has_votes = await _namesake_voted(repo)
    found: set[int] = set()
    for actor_id in actor_ids:
        actor = await repo.get_actor(actor_id)
        if actor is None:
            continue
        snapshot = (actor.raw or {}).get(SiteName.AVBASE.value)
        basis = snapshot.get("current_name_basis") if isinstance(snapshot, Mapping) else None
        alias = label_alias(basis if isinstance(basis, str) else None)
        if (alias and match_key(alias) == match_key(actor.name)) or await has_votes(actor):
            found.add(actor_id)
    return found


async def _later_credit_names(repo: Repository, actor_ids: Sequence[int]) -> set[int]:
    """(fork) avbase 页还有别的名字的: 按原页重解析出原创作品后定名规则可能改名."""
    found: set[int] = set()
    for actor_id in actor_ids:
        actor = await repo.get_actor(actor_id)
        if actor is None:
            continue
        try:
            avbase = ActorMetadata.model_validate((actor.raw or {}).get(SiteName.AVBASE.value))
        except ValueError:
            continue
        if may_have_newer_name(avbase, actor.name):
            found.add(actor_id)
    return found


async def _generic_name_chains(repo: Repository, actor_ids: Sequence[int]) -> set[int]:
    """(Q277) 通用展示名的演员靠作品表链或跨站作品号重合认下、与库里影片零重合、名字与生日都对不上的页面."""
    wanted = set(actor_ids)
    records: dict[int, dict[str, tuple[str, Mapping[str, object]]]] = {}
    for row in await repo.list_actor_identity_records():
        if row.actor_id in wanted and row.status == SiteStatus.ACCEPTED:
            records.setdefault(row.actor_id, {})[row.site] = (row.evidence, row.detail or {})
    found: set[int] = set()
    for actor_id, sites in records.items():
        chained = [
            s
            for s, (_, d) in sites.items()
            if (d.get("chain") == ChainKind.FILMS and d.get(ZERO_OVERLAP))
            or (d.get("cross_site_with") and not d.get("matched_numbers"))
        ]
        if not chained or (actor := await repo.get_actor(actor_id)) is None:
            continue
        pages: dict[str, ActorMetadata] = {}
        for site in sites:
            try:
                pages[site] = ActorMetadata.model_validate((actor.raw or {}).get(site))
            except ValueError:
                continue
        own = identity_key(actor.name)
        for site in chained:
            # 与 ``apply_chain`` 同一口径: 直接核对通过的 (经链认下的、混了别人作品的不算), 加主名就是展示名的
            others = [
                m
                for s, m in pages.items()
                if s != site
                and (
                    (
                        sites[s][0] == Evidence.CONFIRMED
                        and not sites[s][1].get("chain")
                        and not sites[s][1].get("cross_site_with")
                        and not sites[s][1].get(PAGE_MIXED)
                    )
                    or (sites[s][0] != Evidence.FOREIGN and m.name and identity_key(m.name) == own)
                )
            ]
            if site in pages and unbacked_generic_chain(pages[site], actor.name, (), others):
                found.add(actor_id)
    return found


async def _miscredited_names(repo: Repository, actor_ids: Sequence[int]) -> set[int]:
    """(fork) 多人片里名字写错一个字、现行规则要合并的两位 (``miscredit_merge``)."""
    lookalikes = lookalike_ids(await repo.list_actor_display_names())
    updater = StageNameUpdater(repo, HotSettings())
    found: set[int] = set()
    for actor_id in actor_ids:
        actor = await repo.get_actor(actor_id)
        for other_id in sorted(lookalikes.get(actor_id, ())):
            other = await repo.get_actor(other_id)
            if actor is not None and other is not None and await miscredit_merge(repo, updater, actor, other):
                found |= {actor_id, other_id}
    return found


async def _borrowed_name_pages(repo: Repository, actor_ids: Sequence[int]) -> set[int]:
    """(fork) 采用着只靠影片侧佐证、其实属于库里另一位的页面的 (``borrowed_pages``)."""
    found: set[int] = set()
    for actor in await repo.get_actors(actor_ids):
        if actor.id is not None and await stored_borrowed(repo, actor):
            found.add(actor.id)
    return found


async def _xslist_works_pages(repo: Repository, actor_ids: Sequence[int]) -> set[int]:
    """(fork) 存着带作品表的 xslist 演员页的."""
    return {
        actor.id
        for actor in await repo.get_actors(actor_ids)
        if actor.id is not None and ((actor.raw or {}).get("xslist") or {}).get("film_numbers")
    }


async def _signed_dmm_id_pages(repo: Repository, actor_ids: Sequence[int]) -> set[int]:
    """(fork) 有没采用的资料页给的 FANZA 编号就是她唯一的 DMM 女优编号的 (现行规则按编号一致认回)."""
    ids = await repo.list_actor_dmm_ids()
    found: set[int] = set()
    for actor in await repo.get_actors([i for i in actor_ids if len(ids.get(i, ())) == 1]):
        assert actor.id is not None
        adopted = {r.site for r in await repo.list_actor_identity_records(actor.id) if r.status == SiteStatus.ACCEPTED}
        if any(
            str(((page or {}).get("provider_ids") or {}).get("fanza")) in ids[actor.id]
            for site, page in (actor.raw or {}).items()
            if site not in adopted
        ):
            found.add(actor.id)
    return found


async def _require_work_index() -> None:
    """(fork) 作品索引读不到时不挑人: 挑了也都保持现名, 规则却记成跑过. 抛出 = 登记不记完成, 下次再跑."""
    if (reason := await actor_work_index.work_index_problem()) is not None:
        raise RuntimeError(f"来源库未就绪, 规则重跑留到下次 ({reason})")


async def _name_doubt_changed(repo: Repository, actor_ids: Sequence[int]) -> set[int]:
    """(fork) 受「现名拿不准进待审」与原创作品按作品号取日期两处改动影响的演员: 按现行规则会提现名待审 (``CurrentName.doubt``) 或会改名的."""
    await _require_work_index()
    updater = StageNameUpdater(repo, HotSettings())
    found: set[int] = set()
    for actor in await repo.get_actors(sorted(set(actor_ids))):
        if actor.id is None:
            continue
        raw = dict(actor.raw or {})
        if (page := await _stored_name_page(actor.id, raw.get(str(SiteName.AVBASE)))) is not None:
            raw[str(SiteName.AVBASE)] = page
        sougouwiki = _stored_snapshot(raw.get(str(SiteName.SOUGOUWIKI)))
        current = await updater.latest_name(actor.model_copy(update={"raw": raw}), sougouwiki)
        if current is not None and (current.doubt or match_key(current.name) != match_key(actor.name)):
            found.add(actor.id)
    return found


async def _name_usage_changed(repo: Repository, actor_ids: Sequence[int]) -> set[int]:
    """(fork) 按现行定现名规则算出来与现状可能不同的演员: 会改名、单人作品上几个名字的使用时间重叠 (提审核或放过), 或挂着重叠待审.

    逐位用存着的 avbase 原页和 sougouwiki 快照算一遍 (与重跑时的输入同一口径). 没有原页、单人作品上又可能署过别的名字的算不了, 保留."""
    await _require_work_index()
    index = await work_index(repo)
    updater = StageNameUpdater(repo, HotSettings())
    unsure = await _other_solo_names(repo, actor_ids)
    pending = {
        row.actor_id
        for row in await repo.list_actor_field_reviews(status=ActorFieldReviewStatus.PENDING)
        if row.field == NAME_OVERLAP_FIELD
    }
    found: set[int] = pending & set(actor_ids)
    for actor in await repo.get_actors(sorted(set(actor_ids) - found)):
        if actor.id is None:
            continue
        raw = dict(actor.raw or {})
        page = await _stored_name_page(actor.id, raw.get(str(SiteName.AVBASE)))
        if page is not None:
            raw[str(SiteName.AVBASE)] = page
        elif actor.id in unsure:
            found.add(actor.id)
            continue
        records = await repo.list_actor_identity_records(actor.id)
        snapshots = trusted_snapshots(raw, {r.site: r.status for r in records})
        # sougouwiki 不在 trusted_snapshots 里, 重跑时单独带上
        sougouwiki = _stored_snapshot(raw.get(str(SiteName.SOUGOUWIKI)))
        credits = await repo.get_actor_name_credits(actor.id)
        if overlapping_periods(name_usage(snapshots, sougouwiki, actor.name, credits, index, presales=True)):
            found.add(actor.id)
            continue
        current = await updater.latest_name(actor.model_copy(update={"raw": raw}), sougouwiki)
        if current is not None and match_key(current.name) != match_key(actor.name):
            found.add(actor.id)
    return found


def _stored_snapshot(snapshot: object) -> ActorMetadata | None:
    """(fork) ``Actor.raw`` 里的一份站点快照; 没有或读不出时 ``None``."""
    if not isinstance(snapshot, Mapping):
        return None
    try:
        return ActorMetadata.model_validate(snapshot)
    except ValueError:
        return None


async def _stored_name_page(actor_id: int, snapshot: object) -> dict[str, object] | None:
    """(fork) avbase 快照按存着的原页重算署名后的样子; 没有快照或原页时 ``None``."""
    if not isinstance(snapshot, Mapping):
        return None
    try:
        meta = ActorMetadata.model_validate(snapshot)
    except ValueError:
        return None
    results: dict[SiteName, ActorMetadata | None] = {SiteName.AVBASE: meta}
    await refresh_stored_credit(results, actor_id)
    updated = results[SiteName.AVBASE]
    return None if updated is None or updated is meta else updated.model_dump(mode="json")


async def _other_solo_names(repo: Repository, actor_ids: Sequence[int]) -> set[int]:
    """(fork) 单人作品上可能署过展示名以外名字的演员: avbase 页有别的名字 (``may_have_newer_name``), 或库里单人影片署过别的写法."""
    found: set[int] = set()
    for actor in await repo.get_actors(actor_ids):
        if actor.id is None:
            continue
        snapshot = (actor.raw or {}).get(str(SiteName.AVBASE))
        if isinstance(snapshot, Mapping):
            try:
                avbase = ActorMetadata.model_validate(snapshot)
            except ValueError:
                avbase = None
            if avbase is not None and may_have_newer_name(avbase, actor.name):
                found.add(actor.id)
                continue
        credits = await repo.get_actor_name_credits(actor.id)
        if any(f.solo and f.name and match_key(f.name) != match_key(actor.name) for f in credits):
            found.add(actor.id)
    return found


async def _cast_evidence_pages(repo: Repository, actor_ids: Sequence[int]) -> set[int]:
    """(fork) 现行影片侧规则可能改判的: 采用着靠影片侧佐证核对通过的页面 (记录里有 ``cast_name``); 影片侧名字比原先少了的;
    采用着的页面列着某个在影片名单里与展示名并列的名字的; 影片署名有写着展示名的「甲（乙）」的.
    宁多不漏."""
    wanted = set(actor_ids)
    adopted: dict[int, dict[str, Mapping[str, object]]] = {}
    for row in await repo.list_actor_identity_records():
        if row.actor_id in wanted and row.status == SiteStatus.ACCEPTED:
            adopted.setdefault(row.actor_id, {})[row.site] = row.detail or {}
    found = {actor_id for actor_id, sites in adopted.items() if any(d.get("cast_name") for d in sites.values())}
    for actor in await repo.get_actors(sorted(adopted.keys() - found)):
        assert actor.id is not None
        refs = await repo.get_actor_film_refs(actor.id)
        listed: set[str] = set()
        for site in adopted[actor.id]:
            listed |= _page_keys(actor.raw, site)
        if refs.cast_candidates != refs.cast_hits or refs.official_names or listed & refs.together_names:
            found.add(actor.id)
    # 一页都没采用、按新规则靠名单里的名字 (``cast_candidates``) 能核对通过的
    for actor in await repo.get_actors(sorted(wanted - adopted.keys())):
        assert actor.id is not None
        if not actor.raw:
            continue
        candidates = {key for key, _ in (await repo.get_actor_film_refs(actor.id)).cast_candidates}
        if candidates and any(candidates & _page_keys(actor.raw, site) for site in actor.raw):
            found.add(actor.id)
    return found


def _page_keys(raw: Mapping[str, object] | None, site: str) -> set[str]:
    """(fork) 这一站快照页面上的名字 (身份比对键); 读不出来的为空."""
    try:
        page = ActorMetadata.model_validate((raw or {}).get(site))
    except ValueError:
        return set()
    return {identity_key(n) for n in (page.name, page.current_name, *page.aliases) if n}


async def _unlinked_bulk_names(repo: Repository, actor_ids: Sequence[int]) -> set[int]:
    """(fork) 资料页列着某个只在无链接名单里与展示名并列的名字的 (那种并列不再算反证, 清单 B-12)."""
    wanted = set(actor_ids)
    adopted: dict[int, set[str]] = {}
    for row in await repo.list_actor_identity_records():
        if row.actor_id in wanted:
            adopted.setdefault(row.actor_id, set()).add(row.site)
    found: set[int] = set()
    for actor in await repo.get_actors(sorted(adopted)):
        assert actor.id is not None
        listed: set[str] = set()
        for site in adopted[actor.id]:
            try:
                page = ActorMetadata.model_validate((actor.raw or {}).get(site))
            except ValueError:
                continue
            listed |= {identity_key(n) for n in (page.name, page.current_name, *page.aliases) if n}
        if listed and listed & await repo.unlinked_costars(actor.id):
            found.add(actor.id)
    return found


async def _cast_candidate_pages(repo: Repository, actor_ids: Sequence[int]) -> set[int]:
    """(fork) 采用着的页面靠影片名单里的名字核对通过, 而那个名字 / 那些片在不含旧 NFO 的候选里已经没有了的."""
    wanted = set(actor_ids)
    relied: dict[int, list[tuple[str, set[str]]]] = {}
    for row in await repo.list_actor_identity_records():
        detail = row.detail or {}
        name, numbers = detail.get("cast_name"), detail.get("cast_matched_numbers")
        if row.actor_id in wanted and row.status == SiteStatus.ACCEPTED and isinstance(name, str):
            listed = {fold_number(str(n)) for n in numbers} if isinstance(numbers, list) else set[str]()
            relied.setdefault(row.actor_id, []).append((identity_key(name), listed))
    found: set[int] = set()
    for actor_id, pages in relied.items():
        # 记录里的番号是 ``fold_number`` 折叠过的, 候选是原番号: 两边都折叠再比
        candidates = {
            key: {fold_number(n) for n in numbers}
            for key, numbers in (await repo.get_actor_film_refs(actor_id)).cast_candidates
        }
        if any(key not in candidates or not numbers <= candidates[key] for key, numbers in pages):
            found.add(actor_id)
    return found


async def _weakly_seconded_birthdays(repo: Repository, actor_ids: Sequence[int]) -> set[int]:
    """(fork) 某个与库内生日差一年以上的取值有两个以上来源组, 其中高于低档的不到两组的."""
    found: set[int] = set()
    for actor in await repo.get_actors(actor_ids):
        kept = actor.birthday or ""
        if actor.id is None or not kept[:4].isdigit():
            continue
        given: dict[str, set[str]] = {}
        for site, value in page_birthdays(actor.raw).items():
            if value[:4].isdigit():
                given.setdefault(value, set()).add(site)
        tiers = actor_settings().birthday_source_tiers
        for value in given:
            # 与运行时同一口径: 错开 ``SLIP_DAYS`` 天以内的算同一值
            sites = set[str]()
            for other, who in given.items():
                if other == value or ((gap := days_apart(value, other)) is not None and gap <= SLIP_DAYS):
                    sites |= who
            far = value[:4] != kept[:4]
            strong = {source_group(s) for s in sites if second_source_tier(tiers, s)}
            if far and len({source_group(s) for s in sites}) >= 2 and len(strong) < 2:
                found.add(actor.id)
    return found


async def _claim_held_actors(repo: Repository, actor_ids: Sequence[int]) -> set[int]:
    """(fork) 有「同一外部页别人也采用着」(``CLAIM_HELD``) 身份记录的: 写着旧艺名的认领页现在可能照用."""
    wanted = set(actor_ids)
    return {
        r.actor_id
        for r in await repo.list_actor_identity_records()
        if r.actor_id in wanted and (r.detail or {}).get(CLAIM_HELD)
    }


async def _zero_overlap_shared_alias_pages(repo: Repository, actor_ids: Sequence[int]) -> set[int]:
    """(fork) 以前凭「另有共同名字」采用、作品表与库里影片零重合的页."""
    wanted = set(actor_ids)
    return {
        r.actor_id
        for r in await repo.list_actor_identity_records()
        if r.actor_id in wanted
        and r.status == SiteStatus.ACCEPTED
        and "另有共同名字" in r.reason
        and (r.detail or {}).get(ZERO_OVERLAP)
    }


async def _limited_name_link_pages(repo: Repository, actor_ids: Sequence[int]) -> set[int]:
    """(fork) 采用着靠影片名单里的名字核对通过、展示名是通用名的: 名字联系现在不算."""
    wanted = set(actor_ids)
    relied = {
        r.actor_id
        for r in await repo.list_actor_identity_records()
        if r.actor_id in wanted and r.status == SiteStatus.ACCEPTED and (r.detail or {}).get("cast_name")
    }
    return {a.id for a in await repo.get_actors(sorted(relied)) if a.id is not None and is_generic_name(a.name)}


async def _page_name_cast_pages(repo: Repository, actor_ids: Sequence[int]) -> set[int]:
    """(fork) 还没核对通过、列着展示名的资料页, 它的主名写在本片的网上出演名单里的."""
    wanted = set(actor_ids)
    records = [r for r in await repo.list_actor_identity_records() if r.actor_id in wanted]
    unproven: dict[int, set[str]] = {}
    for row in records:
        if row.evidence != Evidence.CONFIRMED:
            unproven.setdefault(row.actor_id, set()).add(row.site)
    found: set[int] = set()
    for actor in await repo.get_actors(sorted(unproven)):
        display = identity_key(actor.name)
        headlines: set[str] = set()
        for site in unproven.get(actor.id or 0, ()):
            page = (actor.raw or {}).get(site)
            if not isinstance(page, dict):
                continue
            aliases = page.get("aliases")
            names = [page.get("name"), page.get("current_name"), *(aliases if isinstance(aliases, list) else [])]
            keys = {identity_key(n) for n in names if isinstance(n, str)}
            if display in keys:
                headlines |= {identity_key(n) for n in names[:2] if isinstance(n, str)} - {display, ""}
        if actor.id is None or not headlines:
            continue
        refs = await repo.get_actor_film_refs(actor.id)
        if headlines & dict(refs.cast_listed).keys() - refs.together_names:
            found.add(actor.id)
    return found


async def _shared_alias_pages(repo: Repository, actor_ids: Sequence[int]) -> set[int]:
    """(fork) 有「只填空 / 没采用」的资料页, 页面主名 (不是罗马字等通用名) 不是展示名、别名里有展示名, 又和核对通过的页面另有一个共同名字的."""
    wanted = set(actor_ids)
    records = [r for r in await repo.list_actor_identity_records() if r.actor_id in wanted]
    confirmed: dict[int, set[str]] = {}
    unused: dict[int, set[str]] = {}
    for row in records:
        if row.evidence == Evidence.CONFIRMED:
            confirmed.setdefault(row.actor_id, set()).add(row.site)
        elif (row.detail or {}).get(FILL_ONLY) or row.status in (SiteStatus.HELD, SiteStatus.UNUSED):
            unused.setdefault(row.actor_id, set()).add(row.site)
    found: set[int] = set()
    for actor in await repo.get_actors(sorted(confirmed.keys() & unused.keys())):
        display = identity_key(actor.name)

        def keys(site: str, raw: Mapping[str, object]) -> list[str]:
            page = raw.get(site)
            if not isinstance(page, dict):
                return []
            aliases = page.get("aliases")
            names = [page.get("name"), page.get("current_name"), *(aliases if isinstance(aliases, list) else [])]
            return [identity_key(n) if isinstance(n, str) else "" for n in names]

        raw = actor.raw or {}
        theirs = {k for site in confirmed.get(actor.id or 0, ()) for k in keys(site, raw)} - {display, ""}
        for site in unused.get(actor.id or 0, ()):
            own = keys(site, raw)
            page = raw.get(site)
            headline = page.get("name") if isinstance(page, dict) else None
            if not isinstance(headline, str) or is_generic_name(headline):
                continue
            if actor.id is not None and own[:1] != [display] and display in own[2:] and theirs.intersection(own):
                found.add(actor.id)
    return found


async def _latin_backed_pages(repo: Repository, actor_ids: Sequence[int]) -> set[int]:
    """(fork) 有够得上两条依据的罗马字主名资料页 (页上有展示名且生日或编号对得上别的页; 或生日一致、作品号与展示名页重合),
    而且这一页现在没采用, 或是靠影片名单名字认的 (含经这样的页跨站认的; 旧 NFO 不再作依据后会掉)."""
    wanted = set(actor_ids)
    records: dict[int, dict[str, tuple[str, Mapping[str, object]]]] = {}
    for r in await repo.list_actor_identity_records():
        if r.actor_id in wanted:
            records.setdefault(r.actor_id, {})[r.site] = (r.status, r.detail or {})
    entries, _ = await repo.list_birthday_placeholders()
    table = table_from_entries([e for e in entries if e.kind != "none"])
    found: set[int] = set()
    for actor in await repo.get_actors(sorted(records)):
        mine = records.get(actor.id or 0, {})
        by_cast = {site for site, (_, detail) in mine.items() if detail.get("cast_name")}
        pages = {s: p for s, snap in (actor.raw or {}).items() if (p := _stored_snapshot(snap)) is not None}
        display = identity_key(actor.name)
        for site, page in pages.items():
            if (
                actor.id is not None
                and site in mine
                and (
                    mine[site][0] != SiteStatus.ACCEPTED
                    or site in by_cast
                    or mine[site][1].get("cross_site_with") in by_cast
                )
                and _could_back(site, page, pages, display, table)
            ):
                found.add(actor.id)
    return found


def _could_back(
    site: str, page: ActorMetadata, pages: Mapping[str, ActorMetadata], display: str, table: PlaceholderTable
) -> bool:
    if not page.name or has_han_or_kana(page.name):
        return False
    others = [(s, p) for s, p in pages.items() if witness_group(s) != witness_group(site)]
    day = (page.birthday or "")[:10]
    same_day = [
        (s, p)
        for s, p in others
        if day and (p.birthday or "")[:10] == day and not (table.unwitnessed(site, day) or table.unwitnessed(s, day))
    ]
    if display in {identity_key(n) for n in (page.name, *page.aliases) if n}:
        return bool(same_day) or any(key in pages and key != site for key in page.provider_ids)
    films = {fold_number(n) for n in page.film_numbers if n}
    return bool(same_day) and any(
        p.name
        and identity_key(p.name) == display
        and len(films & {fold_number(n) for n in p.film_numbers if n}) >= CROSS_SITE_MIN_COMMON
        for _, p in others
    )


async def _short_name_body_pages(repo: Repository, actor_ids: Sequence[int]) -> set[int]:
    """(fork) 采用着的零重合短名页, 生日年份或身高与多来源一致值冲突的."""
    wanted = set(actor_ids)
    records: dict[int, dict[str, tuple[str, Mapping[str, object]]]] = {}
    for r in await repo.list_actor_identity_records():
        if r.actor_id in wanted:
            records.setdefault(r.actor_id, {})[r.site] = (r.status, r.detail or {})
    rules = IdentityRules.from_config(actor_settings())
    found: set[int] = set()
    for actor in await repo.get_actors(sorted(records)):
        mine = records.get(actor.id or 0, {})
        pages: dict[str, ActorMetadata] = {}
        for site, snapshot in (actor.raw or {}).items():
            if mine.get(site, ("", {}))[0] == SiteStatus.ACCEPTED and (page := _stored_snapshot(snapshot)) is not None:
                pages[site] = page
        for site, page in pages.items():
            name = page.name or ""
            if (
                actor.id is not None
                and mine[site][1].get(ZERO_OVERLAP)
                and name
                and (is_generic_name(name) or is_weak_name(name))
                and body_contradiction(site, page, pages, rules)
            ):
                found.add(actor.id)
    return found


async def _shared_page_actors(repo: Repository, actor_ids: Sequence[int]) -> set[int]:
    """(fork) 采用着的页面记着库里别人也收着 (``page_claims``) 的演员."""
    wanted = set(actor_ids)
    return {
        r.actor_id
        for r in await repo.list_actor_identity_records()
        if r.actor_id in wanted and r.status == SiteStatus.ACCEPTED and (r.detail or {}).get("page_claims")
    }


async def _same_page_pairs(repo: Repository, actor_ids: Sequence[int]) -> set[int]:
    """(fork) 和库里另一位手里是同一页、页上列着两人的展示名、一方采用着的演员 (``pages_listing_both``; 两位都挑).
    弱名只按名字本身判 (不查多人共用), 多挑几位无妨."""
    statuses: dict[int, dict[str, str]] = {}
    fill: dict[int, set[str]] = {}
    for r in await repo.list_actor_identity_records():
        statuses.setdefault(r.actor_id, {})[r.site] = r.status
        if (r.detail or {}).get(FILL_ONLY):
            fill.setdefault(r.actor_id, set()).add(r.site)
    sides: dict[int, Side] = {}
    held: dict[int, dict[str, ActorMetadata]] = {}
    pages: dict[tuple[str, str], set[int]] = {}
    for actor in await repo.get_actors(sorted(statuses)):
        if actor.id is None:
            continue
        own = statuses[actor.id]
        sides[actor.id] = Side(actor.name, trusted_snapshots(actor.raw, own, fill.get(actor.id, set())))
        held[actor.id] = {}
        for site, payload in (actor.raw or {}).items():
            if own.get(site) == SiteStatus.FOREIGN or not isinstance(payload, dict):
                continue
            try:
                meta = ActorMetadata.model_validate(payload)
            except ValueError:
                continue
            held[actor.id][site] = meta
            if ref := page_ref(site, meta):
                pages.setdefault((site, ref), set()).add(actor.id)
    wanted, found = set(actor_ids), set()
    for ids in pages.values():
        if len(ids) < 2 or not ids & wanted:
            continue
        ordered = sorted(ids)
        for i, a in enumerate(ordered):
            for b in ordered[i + 1 :]:
                names = (sides[a].name, sides[b].name)
                weak = [n for n in names if is_weak_name(n) or is_short_kana(n)]
                if pages_listing_both(sides[a], sides[b], (held[a], held[b]), weak_names=weak):
                    found |= {a, b} & wanted
    return found


async def _page_only_declines(repo: Repository, actor_ids: Sequence[int]) -> set[int]:
    """(fork) 在只凭「各立一页」记的「不是同一人」里、网上名单没有并列两人的演员."""
    found: set[int] = set()
    declined: dict[str, list[list[str]]] = {}  # 一次取出按名字建索引, 不逐位查一遍
    for _row, names in await repo.list_program_declines(None, DECLINE_PREFIX, PAGE_ONLY_MARKER):
        for name in set(names):
            declined.setdefault(name, []).append(names)
    for actor in await repo.get_actors(actor_ids):
        for names in declined.get(actor.name, []):
            people = await repo.get_actors_by_names(names)
            if actor.id is not None and len(people) == 2 and not await co_listed_films(repo, people[0], people[1]):
                found.add(actor.id)
    return found


async def _two_official_ids(repo: Repository, actor_ids: Sequence[int]) -> set[int]:
    """(fork) 名下影片署名里有两个以上 DMM 官方编号的: 拆人规则只作用于她们."""
    return await repo.actors_with_two_official_ids(actor_ids)


async def _misfiled_merge_targets(repo: Repository, actor_ids: Sequence[int]) -> set[int]:
    """(fork) 并进过依据不成立的两条官方记录的演员."""
    return await repo.actors_with_misfiled_merges(actor_ids)


async def _stranded_film_targets(repo: Repository, actor_ids: Sequence[int]) -> set[int]:
    """(fork) 撤过别名、还有只靠它挂着又认得出另一位的片的演员."""
    return await repo.actors_with_stranded_films(actor_ids)


async def _split_actor_films(repo: Repository, lineage: LineageStore, sources: SourcesStore | None) -> set[int]:
    """(fork) 拆分过的两位名下的片 (含没有官方编号、没跟着搬的): 按拆开后的条目重算署名."""
    return await repo.films_of_split_actors()


async def _alias_holders(repo: Repository, actor_ids: Sequence[int]) -> set[int]:
    """(fork) 名下有只靠别名认来、按现行规则不是她的片的 (``aggregate/alias_scope.py``)."""
    return await repo.alias_reassign_candidates(actor_ids)


async def _non_intro_taglines(repo: Repository, actor_ids: Sequence[int]) -> set[int]:
    """(fork) 一句话介绍栏放的只是名字或年份的 (手填并锁定的不算: 重跑也不改它)."""
    return {
        actor.id
        for actor in await repo.get_actors(actor_ids)
        if actor.id is not None
        and not_intro_tagline(actor.tagline)
        and ActorField.TAGLINE not in locked_fields_of(actor)
    }


def _has_official_series(raw: Mapping[str, object]) -> bool:
    """有身份没问题的现行官方快照给了成形的系列名: 系列闸只认它, 别的来源怎么放宽都不影响."""
    for key, snap in raw.items():
        if str(key).split(":", 1)[0] not in OFFICIAL_ACTOR_SITES or not isinstance(snap, Mapping):
            continue
        series = snap.get("series")
        if IDENTITY_MARK in snap or STALE_MARK in snap or not isinstance(series, str):
            continue
        if len(match_key(series)) > 1 and not series.strip().endswith(("…", "...")):
            return True
    return False


async def _shared_series_films(repo: Repository, lineage: LineageStore, sources: SourcesStore | None) -> set[int]:
    """(fork, 清单 A-21) 官方没给系列、别的来源给的系列名另有别的番号或官方系列清单在用的片: 只有这些片的系列取舍会变."""
    census = await repo.series_census(fresh=True)
    found: set[int] = set()
    async for metadata_id, _tags, raw in repo.iter_live_raws():
        if _has_official_series(raw):
            continue
        for key, snap in raw.items():
            if str(key).split(":", 1)[0] in NON_INDEPENDENT_SITES or not isinstance(snap, Mapping):
                continue
            series = snap.get("series")
            if not isinstance(series, str) or not (name := match_key(series)):
                continue
            if len(census.films.get(name, {})) > 1 or name in census.catalog:
                found.add(metadata_id)
                break
    return found


async def series_evidence_films(repo: Repository) -> list[tuple[str, ContentType, str, str]]:
    """(fork, 清单 A-21) 系列空着、要联网取证或建待审的片 ``(番号, 类型, 版本, 站)``: javdb 给了系列名而没有第二部在用、还没抓过系列页的
    (站 ``javdb``: 联网重刮, 爬虫抓系列页); 有来源只给了单字母系列名的 (站为空: 离线重刮建待审)."""
    census = await repo.series_census(fresh=True)
    found: list[tuple[str, ContentType, str, str]] = []
    async for metadata_id, tags, raw in repo.iter_live_raws():
        if _has_official_series(raw):
            continue
        wanted: list[tuple[str, str]] = []
        for key, snap in raw.items():
            site = str(key).split(":", 1)[0]
            if site in NON_INDEPENDENT_SITES or not isinstance(snap, Mapping):
                continue
            series = snap.get("series")
            if isinstance(series, str) and (name := match_key(series)):
                letter = len(name) == 1 and name.isascii() and name.isalpha()
                if letter or (site == SiteName.JAVDB and not snap.get("series_works")):
                    wanted.append(("" if letter else site, series))
        if not wanted:
            continue
        meta = await repo.get_metadata(metadata_id)
        if meta is None or meta.series:
            continue
        for site, series in wanted:
            if site and (
                not census.needs_series_page(series, meta.number)
                or not_a_series_reason(series, titles=[], tags=tags, census=census, number=meta.number)
            ):
                continue
            found.append((meta.number, meta.content_type, meta.variant or "", site))
            break
    return found


async def _edition_conflict_films(
    repo: Repository,
    lineage: LineageStore,
    sources: SourcesStore | None,
    tolerance: EditionTolerance = DEFAULT_TOLERANCE,
) -> set[int]:
    """(fork) 文件片长与网上每个来源都对不上的片 (``conflicting_minutes``): 要记版次待审."""
    found: set[int] = set()
    async for metadata_id, _tags, raw in repo.iter_live_raws():
        facts = await load_file_facts(repo, metadata_id)
        edition = EditionFacts(seconds=facts.seconds, height=facts.height, name=facts.name, tolerance=tolerance)
        if conflicting_minutes(usable_snapshots(raw), edition) is not None:
            found.add(metadata_id)
    return found


async def _no_films(repo: Repository, lineage: LineageStore, sources: SourcesStore | None) -> set[int]:
    """(fork) 只为排联网补问的登记 (新接的来源库里还没有快照): 没有要离线重算的片."""
    return set()


# ---- (fork) B 批 0102 第 2 组的登记 ----


async def _excluded_ref_films(repo: Repository, lineage: LineageStore, sources: SourcesStore | None) -> set[int]:
    """(Q316) 链接 / 站内编号里还有被身份核对排除掉的来源键的片."""
    found: set[int] = set()
    async for metadata_id, raw in repo.iter_identity_marked_raws():
        excluded = {
            key
            for key, snap in raw.items()
            if isinstance(snap, Mapping)
            and isinstance(mark := snap.get(IDENTITY_MARK), Mapping)
            and mark.get("state") == "excluded"
        }
        meta = await repo.get_metadata(metadata_id) if excluded else None
        if meta is not None and excluded & {*(meta.source_urls or {}), *(meta.external_ids or {})}:
            found.add(metadata_id)
    return found


async def _split_release_films(repo: Repository, lineage: LineageStore, sources: SourcesStore | None) -> set[int]:
    """(Q409) 各来源写的发售日期不止一个的片 (只有这些片的取值随多数规则变)."""
    return {
        metadata_id
        async for metadata_id, _, raw in repo.iter_live_raws()
        if len(
            {
                day
                for snap in raw.values()
                if isinstance(snap, Mapping)
                for name in ("release", "release_physical", "release_digital")
                if (day := snap.get(name))
            }
        )
        > 1
    }


async def _maker_title_films(repo: Repository, lineage: LineageStore, sources: SourcesStore | None) -> set[int]:
    """(Q409) 片名取自片商官网的片."""
    found: set[int] = set()
    for site in STUDIO_OFFICIAL_SITES:
        found |= await repo.metadata_ids_sourced_from(site, "title")
    return found


async def _unmerged_ref_films(repo: Repository, lineage: LineageStore, sources: SourcesStore | None) -> set[int]:
    """(Q516) 快照里有评分 / 链接 / 站内编号而影片现值里没有这个来源键的片; 带身份标记的来源不算."""
    found: set[int] = set()
    async for metadata_id, _, raw in repo.iter_live_raws():
        offered = [
            (key, snap) for key, snap in raw.items() if isinstance(snap, Mapping) and not snap.get(IDENTITY_MARK)
        ]
        if not any(s.get("score") is not None or s.get("source_url") or s.get("external_id") for _, s in offered):
            continue
        if (meta := await repo.get_metadata(metadata_id)) is None:
            continue
        if any(
            (snap.get("score") is not None and key not in (meta.scores or {}))
            or (snap.get("source_url") and key not in (meta.source_urls or {}))
            or (snap.get("external_id") and key not in (meta.external_ids or {}))
            for key, snap in offered
        ):
            found.add(metadata_id)
    return found


async def _avbase_unpictured_films(repo: Repository, lineage: LineageStore, sources: SourcesStore | None) -> set[int]:
    """(Q284) 有 avbase 快照、剧照一组都没下到 (没有剧照, 或首张全不在缓存里) 的片. 不看快照里有没有
    ``verified_stills``: 这批挑片在重新解析之后还要再用一次 (定向补取)."""
    with_avbase = {metadata_id async for metadata_id, _, raw in repo.iter_live_raws() if "avbase" in raw}
    firsts: dict[int, set[str]] = {}
    for metadata_id in with_avbase:
        if (meta := await repo.get_metadata(metadata_id)) is not None:
            firsts[metadata_id] = {urls[0] for urls in (meta.extrafanart_urls or {}).values() if urls}
    cached = await repo.cached_resource_urls(set().union(*firsts.values()))
    return {metadata_id for metadata_id, urls in firsts.items() if not urls & cached}


MOVIE_TARGETS: dict[str, Callable[[Repository, LineageStore, SourcesStore | None], Awaitable[set[int]]]] = {
    "PR425-cast2": _costar_pages,
    "lineage-sources": _unmatched_records,
    "weak-cast": _weak_casts_asked,
    "duga-compare": _duga_compared,
    "edition-cover": _edition_cover_films,
    "bare-host-images": _bare_host_images,
    "legacy-identity-marks": _legacy_marked_films,
    "rerun-gaps": _rerun_gap_films,
    "cast-mention-whole-name": _mention_changed,
    "film-page-date": _other_film_entries,
    "identity-marks-cleared": _stuck_identity_marks,
    "image-redo-wait": _image_waiting,
    "plot-voided-restore": _voided_plot_films,
    "unmask-review": _unmask_review_films,
    "costar-own-rows": _open_costar_films,
    "unmask-school-restore": _unmask_school_films,
    "lineage-resync": _unrecorded_origins,
    "links-restore": _lost_links,
    "actor-split-films": _split_actor_films,
    "page-entry-films": _page_entry_films,
    "cast-b23": _single_source_films,
    "series-title-a21": _shared_series_films,
    "unmask-option-scores": _unmask_scored_films,
    "unmask-ask-reference": _unmask_reference_films,
    "tag-single-archive": _single_archive_tag_films,
    "nfo-tags-unused": _nfo_sourced_tags,
    "mgstage-version-a08": _mgstage_films,
    "cast-page-seat": _single_page_films,
    "cast-page-entry-mismatch": _single_page_films,
    "edition-file-conflict": _edition_conflict_films,
    "disc-before-streaming": _disc_before_streaming_films,
    "dmm-catalog-dvd-cid": _catalog_dvd_missed,
    "rejudge-void-stale-marks": _void_marked_films,
    "dmm-catalog-cover-cid": _catalog_cover_missed,
    "stills-other-edition": _mixed_edition_stills,
    "cover-hd-first": _hd_cover_films,
    "cover-hd-first-download": _hd_cover_download_films,
    "portrait-cover-rescue": _coverless_films,
    "sample-picture-jacket": _sample_jacket_films,
    "b0102-excluded-refs": _excluded_ref_films,
    "b0102-release-majority": _split_release_films,
    "b0102-title-typo": _maker_title_films,
    "b0102-fresh-site-refs": _unmerged_ref_films,
    "b0102-avbase-verified-stills": _avbase_unpictured_films,
    "duga-cover-fill": _duga_coverless_films,
    "costar-given-full": _given_cast_films,
    "costar-cast-notes": _noted_page_costar_films,
    "costar-group-notes": _noted_page_costar_films,
    "cast-wiki-listed-verified": _wiki_listed_films,
    "cast-same-seat": _two_group_single_films,
    "cast-romaji-credit": _romaji_credit_films,
    "rescue-reissue-page": _rescue_reissue_films,
    "translate-echo": _echoed_translation_films,
    "unmask-keep-exit": _unmask_keep_films,
    "unmask-unequal-source": _unmask_unequal_films,
    "unmask-official-series": _unmask_official_series_films,
    "unmask-pending-reask": _unmask_pending_films,
    "avwikidb-source": _no_films,  # (fork)
}
ACTOR_TARGETS: dict[str, Callable[[Repository, Sequence[int]], Awaitable[set[int]]]] = {
    "actor-films-cap-rest": _truncated_sougouwiki,
    "actor-films-cap": _truncated_films,
    "PR429-actor-shared-id": _contested_ids,
    "actor-page-costars": _unread_costar_pages,
    "actor-film-page-date": _undated_film_pages,
    "actor-alias-page-fill": _alias_pages,
    "actor-namesake-body": _namesake_pages_and_credits,
    "actor-shared-placeholder-birthday": _shared_placeholder_birthdays,
    "actor-early-day-birthday": _early_day_birthdays,
    "actor-whole-measurement-set": _pieced_measurements,
    "actor-page-id-owner": _page_id_owners,
    "actor-namesake-merge": _namesake_merge_and_label_alias,
    "actor-original-credit": _later_credit_names,
    "actor-generic-chain": _generic_name_chains,
    "actor-cast-miscredit": _miscredited_names,
    "actor-borrowed-name": _borrowed_name_pages,
    "actor-alias-scope": _alias_holders,
    "actor-cast-evidence": _cast_evidence_pages,
    "actor-page-own-rows": _outdated_own_rows,
    "actor-xslist-works": _xslist_works_pages,
    "actor-dmm-id-signed": _signed_dmm_id_pages,
    "actor-decline-needs-evidence": _page_only_declines,
    "actor-split-rules": _two_official_ids,
    "actor-merge-misfiled": _misfiled_merge_targets,
    "actor-alias-relink": _stranded_film_targets,
    "actor-page-film-entries": _numbers_only_additions,
    "actor-sole-source-profile": _held_pages_with_works,
    "actor-name-tagline": _non_intro_taglines,
    "actor-minnano-overview-keep": _changed_minnano_overviews,
    "actor-name-usage": _name_usage_changed,
    "actor-name-doubt": _name_doubt_changed,
    "actor-bulk-cast-links": _unlinked_bulk_names,
    "actor-overview-figures-only": _figures_only_overviews,
    "actor-lone-new-year-birthday": _lone_new_year_birthdays,
    "actor-cast-candidates-no-nfo": _cast_candidate_pages,
    "actor-birthday-low-tier-second": _weakly_seconded_birthdays,
    "actor-cast-page-name-evidence": _page_name_cast_pages,
    "actor-alias-shared-name": _shared_alias_pages,
    "actor-claim-former-name": _claim_held_actors,
    "actor-alias-shared-zero-overlap": _zero_overlap_shared_alias_pages,
    "actor-name-link-limits": _limited_name_link_pages,
    "actor-linked-cast-counter": _unlinked_bulk_names,
    "actor-minnano-overview-facts": _factless_minnano_overviews,
    "actor-latin-page-backing": _latin_backed_pages,
    "actor-short-name-body": _short_name_body_pages,
    "actor-shared-page": _shared_page_actors,
    "actor-same-page-pair": _same_page_pairs,
}


async def _split_page_ids(repo: Repository, actor_ids: Sequence[int]) -> set[int]:
    """(fork) 某个外部编号上, 库里现值与各采用页给的值归一后不全相同的演员."""
    found: set[int] = set()
    async for actor, pages in _used_pages(repo, actor_ids):
        claimed: dict[str, set[str]] = {}
        for page in pages.values():
            ids = page.get("provider_ids")
            for key, raw in ids.items() if isinstance(ids, dict) else ():
                if (norm := normalize_id(key, raw)) is not None:
                    claimed.setdefault(key, set()).add(norm)
        for key, values in claimed.items():
            kept = normalize_id(key, (actor.provider_ids or {}).get(key))
            if len(values | ({kept} if kept is not None else set())) > 1 and actor.id is not None:
                found.add(actor.id)
    return found


ACTOR_TARGETS["actor-id-vote"] = _split_page_ids


async def movie_targets(
    rule_ids: Collection[str],
    repo: Repository,
    lineage: LineageStore,
    sources: SourcesStore | None,
    *,
    edition_tolerance: EditionTolerance = DEFAULT_TOLERANCE,
) -> set[int]:
    """这几条影片登记影响的影片 id."""
    if unknown := set(rule_ids) - MOVIE_TARGETS.keys():
        raise ValueError(f"这些登记没有写怎么挑受影响的影片: {'、'.join(sorted(unknown))}")
    found: set[int] = set()
    for rule_id in rule_ids:
        if MOVIE_TARGETS[rule_id] is _edition_conflict_films:  # 按设置里的版次容差挑
            found |= await _edition_conflict_films(repo, lineage, sources, edition_tolerance)
        else:
            found |= await MOVIE_TARGETS[rule_id](repo, lineage, sources)
    return found


async def actor_targets(rule_ids: Collection[str], repo: Repository, actor_ids: Sequence[int]) -> list[int]:
    """``actor_ids`` 里受这几条演员登记影响的, 保持次序."""
    found: set[int] = set()
    for rule_id in rule_ids:
        found |= await ACTOR_TARGETS[rule_id](repo, actor_ids)
    return [i for i in actor_ids if i in found]


async def _unadopted_page_links(repo: Repository, actor_ids: Sequence[int]) -> set[int]:
    """(fork) 来源网址里有没采用的页的、gfriends 图片文件名是另一位演员的, 与有依据不成立的合并待撤回的 (撤回时补改挂漏掉的片)."""
    unadopted: dict[int, set[str]] = {}
    for row in await repo.list_actor_identity_records():
        if row.status and row.status != SiteStatus.ACCEPTED:
            unadopted.setdefault(row.actor_id, set()).add(row.site)
    found = await _misfiled_merge_targets(repo, actor_ids)
    for actor in await repo.get_actors(sorted(actor_ids)):
        assert actor.id is not None
        linked = unadopted.get(actor.id, set()) & set(actor.source_urls or {})
        if linked and linked - await repo.trusted_actor_sites(actor.id):
            found.add(actor.id)
            continue
        page = _stored_snapshot((actor.raw or {}).get(SiteName.GFRIENDS))
        if page is not None and await borrowed_image_owner(
            repo, actor, page, aliases=await repo.get_actor_aliases(actor.id)
        ):
            found.add(actor.id)
    return found


ACTOR_TARGETS["actor-adopted-page-links"] = _unadopted_page_links


async def _no_rescrape(repo: Repository, actor_ids: Sequence[int]) -> set[int]:
    """(fork) 只做一次性动作 (``ACTOR_ACTIONS``), 没有要重算的演员."""
    return set()


ACTOR_TARGETS["actor-orphan-restore"] = _no_rescrape
ACTOR_TARGETS["actor-q561-birthday-origin"] = _no_rescrape  # (fork) 只收紧以后的自动合并

ACTOR_ACTIONS: dict[str, Callable[[Repository], Awaitable[object]]] = {
    "actor-orphan-restore": restore_complete_orphan_actors,
}
"""(fork) 演员登记里挑人重算之前先做的动作; 可以重复执行 (做过的自己跳过)."""


async def _one_off_names_and_level_figures(repo: Repository, actor_ids: Sequence[int]) -> set[int]:
    """(fork) 受这几处改动影响的演员: 新名只署过一次、按现名之后的原创保持现名的; 库里身高三围是独立来源组数打平一方的; 身高三围生日还挂着待审的."""
    await _require_work_index()
    updater = StageNameUpdater(repo, HotSettings())
    wanted = set(actor_ids)
    found = {
        row.actor_id
        for row in await repo.list_actor_field_reviews(status=ActorFieldReviewStatus.PENDING)
        if row.field in VOTE_FIELDS and row.actor_id in wanted
    }
    unsure = await _other_solo_names(repo, actor_ids)
    for actor in await repo.get_actors(actor_ids):
        if actor.id is None or actor.id in found:
            continue
        raw = dict(actor.raw or {})
        pages: dict[str, ActorMetadata] = {}
        for site, snapshot in raw.items():
            if (meta := _stored_snapshot(snapshot)) is not None:
                pages[site] = meta
        if (
            drop_lone_stash_box(pages) != pages
            or group_birthday_conflict(pages) is not None
            or holds_level_figure({f: getattr(actor, f) for f in VOTE_FIELDS}, raw)
        ):
            found.add(actor.id)
            continue
        if actor.id not in unsure:
            continue
        if (page := await _stored_name_page(actor.id, raw.get(str(SiteName.AVBASE)))) is None:
            continue
        raw[str(SiteName.AVBASE)] = page
        sougouwiki = _stored_snapshot(raw.get(str(SiteName.SOUGOUWIKI)))
        current = await updater.latest_name(actor.model_copy(update={"raw": raw}), sougouwiki)
        if current is not None and (ONE_OFF_MARK in current.basis or LATER_MARK in current.basis):
            found.add(actor.id)
    return found


ACTOR_TARGETS["actor-one-off-name"] = _one_off_names_and_level_figures


async def _followed_avatars(repo: Repository, actor_ids: Sequence[int]) -> set[int]:
    """(fork) 库里的头像里有只填空页、或没采用但网址还留着的页的图的演员."""
    fill = {str(SiteName.JAVDATABASE), str(SiteName.AVWIKI_PERFECT)}
    found: set[int] = set()
    for actor in await repo.get_actors(actor_ids):
        assert actor.id is not None
        sites = {site for site in actor.raw or {} if site in fill}
        for row in await repo.list_actor_identity_records(actor.id):
            unadopted = row.status != SiteStatus.ACCEPTED and row.site in (actor.source_urls or {})
            if unadopted or (row.detail or {}).get(FILL_ONLY):
                sites.add(row.site)
        for site in sites:
            page = _stored_snapshot((actor.raw or {}).get(site))
            if page is not None and set(page.image_urls) & set(actor.image_urls or []):
                found.add(actor.id)
    return found


ACTOR_TARGETS["actor-avatar-follows-link"] = _followed_avatars


async def _q319_conflicts(repo: Repository, actor_ids: Sequence[int]) -> set[int]:
    """(fork) 编号与采用页给的值不全相同的、有认领页记录的、有没采用但网址还链着的页的演员."""
    found: set[int] = set()
    for pick in (_split_page_ids, _claim_held_actors, _unadopted_page_links):
        found |= await pick(repo, actor_ids)
    return found


ACTOR_TARGETS["actor-q319-conflicts"] = _q319_conflicts


async def _q319_released(repo: Repository, actor_ids: Sequence[int]) -> set[int]:
    """(fork, Q319) 有官方名单冲突、却靠作品号重合放回的资料页记录的演员 (放不放得住按现行规则重判)."""
    return set(actor_ids) & {
        row.actor_id
        for row in await repo.list_actor_identity_records()
        if row.detail.get("official_conflict_count") and row.detail.get("cross_site_with")
    }


ACTOR_TARGETS["actor-q319-conflict-release"] = _q319_released


async def _hmv_cast_films(repo: Repository, lineage: LineageStore, sources: SourcesStore | None) -> set[int]:
    """(fork) 库里 HMV 快照带出演者的片 (清单 A-39): 只有这些片的名单可能靠 HMV 一家进人."""
    return {
        metadata_id
        async for metadata_id, _, raw in repo.iter_live_raws()
        if any(
            corroborate_only(key) and isinstance(snapshot, Mapping) and snapshot.get("actors")
            for key, snapshot in (raw or {}).items()
        )
    }


MOVIE_TARGETS["costar-hmv-corroborate"] = _hmv_cast_films
MOVIE_TARGETS["cast-hmv-javlibrary-pair"] = _hmv_cast_films


async def _sougou_work_entry_pages(repo: Repository, actor_ids: Sequence[int]) -> set[int]:
    """(fork, Q522) sougouwiki 演员页快照记了作品条目里其他出演者的演员: 只有这些页要用存着的原文重读 (漏掉的「?」新建链接名字)."""
    return {
        actor.id
        for actor in await repo.get_actors(actor_ids)
        if actor.id is not None
        and isinstance(page := (actor.raw or {}).get(SiteName.SOUGOUWIKI), Mapping)
        and page.get("film_costars")
    }


ACTOR_TARGETS["actor-q522-sougou-add-links"] = _sougou_work_entry_pages


async def _q529_pages(repo: Repository, actor_ids: Sequence[int]) -> set[int]:
    """(fork, Q529) 有 minnano / DMM 女优页快照的演员 (重读别名与读音)."""
    return {
        actor.id
        for actor in await repo.get_actors(actor_ids)
        if actor.id is not None and {SiteName.MINNANO, SiteName.DMM} & set(actor.raw or {})
    }


ACTOR_TARGETS["actor-q529-profile-fields"] = _q529_pages


async def _q529_doubtful_fanza(repo: Repository, actor_ids: Sequence[int]) -> set[int]:
    """(fork, Q529) 库里女优编号从没以她本人的名字署过名、而别的官方编号署过的演员: 要取库里编号的 DMM 女优页核对 (存疑的记待审,
    ``handlers/actor_scrape._fanza_doubt``; 口径两边一致)."""
    accepted: dict[int, set[str]] = {}
    for row in await repo.list_actor_identity_records():
        if row.status == SiteStatus.ACCEPTED and row.site != SiteName.DMM:
            accepted.setdefault(row.actor_id, set()).add(row.site)
    found: set[int] = set()
    for actor in await repo.get_actors(actor_ids):
        if actor.id is None or not (kept := normalize_id("fanza", (actor.provider_ids or {}).get("fanza"))):
            continue
        names = [actor.name, *await repo.get_actor_aliases(actor.id)]
        for site in accepted.get(actor.id, ()):
            page = (actor.raw or {}).get(site)
            if isinstance(page, Mapping) and isinstance(name := page.get("name"), str):
                names.append(name)
        credited = await repo.get_actor_credit_ids(actor.id, names)
        if credited and kept not in credited and kept not in await repo.get_actor_recorded_dmm_ids(actor.id):
            found.add(actor.id)
    return found


ACTOR_TARGETS["actor-q529-fanza-check"] = _q529_doubtful_fanza


async def _q535_films(repo: Repository, lineage: LineageStore, sources: SourcesStore | None) -> set[int]:
    """(fork, Q535) 官方署名全是占位 / 只写名 / 角色名形态而别的来源写着别人的片, 与网上名单里有连写共演名的片."""
    found: set[int] = set()
    async for metadata_id, _, raw in repo.iter_live_raws():
        official: set[str] = set()
        others: set[str] = set()
        joined = False
        for key, snapshot in (raw or {}).items():
            site = key.split(":", 1)[0]
            if site == LEGACY_NFO_KEY or not isinstance(snapshot, Mapping):
                continue
            names = [str(a.get("name") or "") for a in snapshot.get("actors") or () if isinstance(a, Mapping)]
            (official if site in OFFICIAL_ACTOR_SITES else others).update(n for n in names if n)
            joined = joined or (site in CAST_CLEANED_SITES and any("・" in n or "･" in n for n in names))
        stand_ins = bool(official) and all(is_role_name(n) or is_stand_in(n) for n in official)
        if joined or (stand_ins and others - official):
            found.add(metadata_id)
    return found


MOVIE_TARGETS["cast-q535-stand-in"] = _q535_films


async def _xslist_birthday_pages(repo: Repository, actor_ids: Sequence[int]) -> set[int]:
    """(fork, Q538) xslist 页给了生日的演员."""
    return {
        actor.id
        for actor in await repo.get_actors(actor_ids)
        if actor.id is not None
        and isinstance(page := (actor.raw or {}).get(SiteName.XSLIST), Mapping)
        and page.get("birthday")
    }


ACTOR_TARGETS["actor-q538-xslist-birthday"] = _xslist_birthday_pages


async def _q527_overviews(repo: Repository, actor_ids: Sequence[int]) -> set[int]:
    """(fork, Q527) 简介只有名字、身材、日期、出道引退一栏的, 与取自 minnano 而不成介绍、不含经历事实的."""
    found = await _figures_only_overviews(repo, actor_ids)
    for actor in await repo.get_actors(actor_ids):
        text = actor.overview
        if actor.id is None or not text or (actor.field_sources or {}).get("overview") != SiteName.MINNANO:
            continue
        if is_thin_overview(text) and not has_facts(text):
            found.add(actor.id)
    return found


ACTOR_TARGETS["actor-q527-bio"] = _q527_overviews


async def _q566_films(repo: Repository, lineage: LineageStore, sources: SourcesStore | None) -> set[int]:
    """(fork, Q566) 身份待审里的同号候选标题只差版次附注的片: 按现行挑法重刮."""
    found: set[int] = set()
    for review in await repo.list_pending_identity_reviews():
        titles = {
            norm_text(strip_edition_markers(parts[4]))
            for row in review.differences or []
            if len(parts := str(row.get("online") or "").split(" / ", 4)) == 5
        }
        if review.metadata_id is not None and len(titles) == 1 and len(review.differences or []) > 1:
            found.add(review.metadata_id)
    return found


MOVIE_TARGETS["film-q566-editions"] = _q566_films


async def _q517_films(repo: Repository, lineage: LineageStore, sources: SourcesStore | None) -> set[int]:
    """(fork, Q517) 共演记录写明「已在名单里」而照旧保留的片 (零交集反证或认不出是本片)."""
    return await repo.costar_films_basis_contains("已在名单里")


MOVIE_TARGETS["cast-q517-strangers"] = _q517_films


async def _q531_pages(repo: Repository, actor_ids: Sequence[int]) -> set[int]:
    """(fork, Q531) 有资料页简介写明生日改正的, 与各站身高相差到进审核门槛 (设置 ``height_review_gap_cm``) 的演员."""
    gap = actor_settings().height_review_gap_cm
    found: set[int] = set()
    for actor in await repo.get_actors(actor_ids):
        pages = [page for page in (actor.raw or {}).values() if isinstance(page, Mapping)]
        heights = [h for page in pages if isinstance(h := page.get("height"), int)]
        if actor.id is not None and (
            any(corrected_birthday(str(page.get("overview") or "")) for page in pages)
            or (heights and max(heights) - min(heights) >= gap)
        ):
            found.add(actor.id)
    return found


ACTOR_TARGETS["actor-q531-stated-dissent"] = _q531_pages


async def _q600_labels(repo: Repository, actor_ids: Sequence[int]) -> set[int]:
    """(fork, Q600) 头像来源记号指着一张图也没留下的站的演员 (手填的除外)."""
    found: set[int] = set()
    for actor in await repo.get_actors(actor_ids):
        origin = (actor.field_sources or {}).get("image_urls")
        if actor.id is None or not origin or not actor.image_urls or origin.split(":", 1)[0] == "manual":
            continue
        page = _stored_snapshot((actor.raw or {}).get(origin))
        if page is None or not set(page.image_urls) & set(actor.image_urls):
            found.add(actor.id)
    return found


ACTOR_TARGETS["actor-q600-avatar-label"] = _q600_labels


async def _q595_unchecked(repo: Repository, actor_ids: Sequence[int]) -> set[int]:
    """(fork, Q595) 性别已知而判定记录里还有 ``unchecked`` 站的演员."""
    unchecked = {row.actor_id for row in await repo.list_actor_identity_records() if row.status == SiteStatus.UNCHECKED}
    return {
        actor.id
        for actor in await repo.get_actors([i for i in actor_ids if i in unchecked])
        if actor.id is not None and actor.gender is not ActorGender.UNKNOWN
    }


ACTOR_TARGETS["actor-q595-gender-settled"] = _q595_unchecked
ACTOR_TARGETS["actor-q273-held-name"] = _name_usage_changed


async def _q328_stranded(repo: Repository, actor_ids: Sequence[int]) -> set[int]:
    """(fork, Q328) 共有页因合并审核未结而挂起、这一对却已没有待审的演员 (待审被旧规则撤掉了): 重刮后重新提待审."""
    held = [
        r
        for r in await repo.list_actor_identity_records()
        if r.status == SiteStatus.HELD and r.detail.get(RIVAL_PAGE) and r.actor_id in set(actor_ids)
    ]
    if not held:
        return set()
    wanted = {r.actor_id for r in held} | {i for r in held for i in r.detail.get("page_claims", ())}
    names = {a.id: a.name for a in await repo.get_actors(sorted(wanted))}
    found: set[int] = set()
    for record in held:
        mine = names.get(record.actor_id)
        rivals = [names[i] for i in record.detail.get("page_claims", ()) if i in names]
        if mine and not any([await repo.find_pending_facet_dedup(FacetKind.ACTOR, [mine, other]) for other in rivals]):
            found.add(record.actor_id)
    return found


ACTOR_TARGETS["actor-q328-stranded-page"] = _q328_stranded


async def _q567_films(repo: Repository, lineage: LineageStore, sources: SourcesStore | None) -> set[int]:
    """(fork, Q567) 共演待审因「有反证 / 发行早于出道 / 只有镜像站写」挂着的片 (按现行规则重判, 定不定得下由规则决定)."""
    return await repo.costar_films_pending(("page_counter", "before_debut", "mirror_unchecked"))


MOVIE_TARGETS["cast-q567-counter"] = _q567_films


_ANGLE_WORD = re.compile(r"<[A-Za-z][^<>]{0,30}>")


async def _lost_angle_words(repo: Repository, lineage: LineageStore, sources: SourcesStore | None) -> set[int]:
    """(fork, Q528) 现行译文记录里有、库里简介缺了的尖括号词 (以前当网页标签删掉了) 的片."""
    wanted: dict[int, set[str]] = {}
    for row in await lineage.rows(TRANSLATIONS, {"field": str(MetadataField.PLOT)}):
        if (metadata_id := row["metadata_id"]) is None:
            continue
        kept = normalize_long_text(str(row["output"] or "")) or ""
        if words := set(_ANGLE_WORD.findall(kept)):
            wanted.setdefault(int(metadata_id), set()).update(words)
    live = set(await repo.live_metadata_ids())
    found: set[int] = set()
    for meta in await repo.get_metadata_by_ids(sorted(live & wanted.keys())):
        if meta.id is not None and meta.plot and any(word not in meta.plot for word in wanted[meta.id]):
            found.add(meta.id)
    return found


MOVIE_TARGETS["angle-word-restore"] = _lost_angle_words


def _films_reparse_changes(
    rule_id: str,
) -> Callable[[Repository, LineageStore, SourcesStore | None], Awaitable[set[int]]]:
    """(fork) 这条登记要重新解析的来源里, 现行解析会读出不同取值的片."""

    async def pick(repo: Repository, lineage: LineageStore, sources: SourcesStore | None) -> set[int]:
        if sources is None:
            return set()
        live = {metadata_id async for metadata_id, _, _ in repo.iter_live_raws()}
        return await films_reparse_would_change(sources, MOVIE_RULES_REPARSE[rule_id], live)

    return pick


async def _part7a_aggregate_films(repo: Repository, lineage: LineageStore, sources: SourcesStore | None) -> set[int]:
    """(fork) 有存档 MGS 评分、官网图名带编号的 nagae 快照、或标题带蓝光 / 租赁标记的快照的片."""
    out: set[int] = set()
    async for metadata_id, _, raw in repo.iter_live_raws():
        for key, snapshot in (raw or {}).items():
            if not isinstance(snapshot, Mapping):
                continue
            site = key.split(":", 1)[0]
            if (
                (site == "wayback_mgstage" and snapshot.get("score") is not None)
                or site == "nagae"
                or marker_kind(snapshot.get("title")) in FORMAT_KINDS
                or (site in STUDIO_OFFICIAL_SITES and is_truncated(str(snapshot.get("title") or "")))
            ):
                out.add(metadata_id)
                break
    return out


MOVIE_TARGETS["part7a-parsers"] = _films_reparse_changes("part7a-parsers")
MOVIE_TARGETS["part7a-aggregate"] = _part7a_aggregate_films
MOVIE_TARGETS["part7a-reparse-gaps"] = _films_reparse_changes("part7a-reparse-gaps")


async def _placeholder_covered_films(repo: Repository, lineage: LineageStore, sources: SourcesStore | None) -> set[int]:
    """(fork, Q573) 首张封面 / 海报网址下不出图、而第二层记过这个字段有过别的首选网址的片 (能不能换回由 ``restored_images`` 定)."""
    conn = await lineage.connection()
    earlier: dict[tuple[str, str, str], set[str]] = {}
    async with conn.execute(
        f"SELECT number, variant, field, value FROM {VALUES} "
        "WHERE field IN ('thumb_urls', 'poster_urls') AND item_index = 0 AND value IS NOT NULL"
    ) as cursor:
        async for number, variant, field, value in cursor:
            earlier.setdefault((number, variant, field), set()).add(json.loads(value))
    doubtful: dict[int, set[str]] = {}
    async for metadata_id, number, variant, thumb, poster in repo.iter_live_covers():
        for field, url in (("thumb_urls", thumb), ("poster_urls", poster)):
            if url and url.startswith("http") and earlier.get((number, variant, field), set()) - {url}:
                doubtful.setdefault(metadata_id, set()).add(url)
    fine = await repo.urls_with_image({url for urls in doubtful.values() for url in urls})
    return {
        metadata_id
        for metadata_id, urls in doubtful.items()
        if any(is_placeholder_url(u) or u not in fine for u in urls)
    }


MOVIE_TARGETS["part7a-placeholder-cover"] = _placeholder_covered_films


async def _q525_short_names(repo: Repository, actor_ids: Sequence[int]) -> set[int]:
    """(fork, Q525) 现名之后的单人作品署通用短名、会提现名待审的演员."""
    await _require_work_index()
    updater = StageNameUpdater(repo, HotSettings())
    unsure = await _other_solo_names(repo, actor_ids)
    found: set[int] = set()
    for actor in await repo.get_actors(actor_ids):
        if actor.id is None or actor.id not in unsure:
            continue
        raw = dict(actor.raw or {})
        if (page := await _stored_name_page(actor.id, raw.get(str(SiteName.AVBASE)))) is not None:
            raw[str(SiteName.AVBASE)] = page
        sougouwiki = _stored_snapshot(raw.get(str(SiteName.SOUGOUWIKI)))
        current = await updater.latest_name(actor.model_copy(update={"raw": raw}), sougouwiki)
        if current is not None and SHORT_NAME_MARK in current.basis:
            found.add(actor.id)
    return found


ACTOR_TARGETS["actor-q525-short-name"] = _q525_short_names


async def _q587_heights(repo: Repository, actor_ids: Sequence[int]) -> set[int]:
    """(fork, Q587) 身高按多数自动结案、别的来源给的身高差到了进审核门槛的演员."""
    wanted = set(actor_ids)
    gap = HotSettings().actor_scraping.height_review_gap_cm
    return {
        row.actor_id
        for row in await repo.list_actor_field_reviews()
        if row.actor_id in wanted
        and row.field == "height"
        and row.resolution == AUTO_MAJORITY
        and heights_apart(row.candidates, gap)
    }


ACTOR_TARGETS["actor-q587-height-majority"] = _q587_heights


async def _q329_marked_fallbacks(repo: Repository, lineage: LineageStore, sources: SourcesStore | None) -> set[int]:
    """(fork, Q329) 兜底站快照带着「没取到」记号的片."""
    found: set[int] = set()
    async for metadata_id, _tags, raw in repo.iter_live_raws():
        if any(
            key.split(":", 1)[0] in RESCUE_SOURCE_IDS
            and isinstance(snap, Mapping)
            and stale_reason(snap) == REASON_NOT_FETCHED
            for key, snap in raw.items()
        ):
            found.add(metadata_id)
    return found


MOVIE_TARGETS["movie-q329-unasked-fallback"] = _q329_marked_fallbacks


async def _q334_substituted_seats(repo: Repository, lineage: LineageStore, sources: SourcesStore | None) -> set[int]:
    """(fork, Q334) 片页里某个混着两个人的资料页所在的站拿乙顶了甲位置的片."""
    return await repo.substituted_seat_films()


MOVIE_TARGETS["movie-q334-substituted-seat"] = _q334_substituted_seats


async def _q320_closed_record_text(repo: Repository, actor_ids: Sequence[int]) -> set[int]:
    """(fork, Q320) 来源已按「无证据」结案、身份记录还写着「请人核对」的演员."""
    asking = {(r.actor_id, r.site) for r in await repo.list_actor_identity_records() if "请人核对" in r.reason}
    closed = {
        row.actor_id
        for row in await repo.list_actor_field_reviews()
        if row.resolution in AUTO_UNVERIFIED and (row.actor_id, row.field.partition(":")[2]) in asking
    }
    return closed & set(actor_ids)


ACTOR_TARGETS["actor-q320-record-text"] = _q320_closed_record_text


async def _q530_borrowed_images(repo: Repository, actor_ids: Sequence[int]) -> set[int]:
    """(fork, Q530) gfriends 图片文件名是另一位演员 (含别名互写但生日年份差得远) 的演员."""
    found: set[int] = set()
    for actor in await repo.get_actors(sorted(actor_ids)):
        assert actor.id is not None
        page = _stored_snapshot((actor.raw or {}).get(SiteName.GFRIENDS))
        if page is not None and await borrowed_image_owner(
            repo, actor, page, aliases=await repo.get_actor_aliases(actor.id)
        ):
            found.add(actor.id)
    return found


ACTOR_TARGETS["actor-q530-borrowed-image"] = _q530_borrowed_images


async def _q325_rescue_and_remaster(repo: Repository, lineage: LineageStore, sources: SourcesStore | None) -> set[int]:
    """(fork, Q325) 带着片名总时数当片长、被打了身份标记的快照, 或混着重制版与原版两种快照的片."""
    found: set[int] = set()
    async for metadata_id, _tags, raw in repo.iter_live_raws():
        titles = [(snap, str(snap.get("title") or "")) for snap in raw.values() if isinstance(snap, Mapping)]
        remaster = {"リマスター" in title for _, title in titles if title}
        marked = any(
            snap.get(IDENTITY_MARK)
            and (hours := re.search(r"全\s*(\d{1,2})\s*時間", title))
            and snap.get("runtime") == int(hours[1]) * 60
            for snap, title in titles
        )
        if marked or remaster == {True, False}:
            found.add(metadata_id)
    return found


MOVIE_TARGETS["movie-q325-rescue-remaster"] = _q325_rescue_and_remaster


async def _q603_official_compilation(repo: Repository, lineage: LineageStore, sources: SourcesStore | None) -> set[int]:
    """(fork, Q603) 片商官网快照标了「総集編」的片."""
    found: set[int] = set()
    async for metadata_id, _tags, raw in repo.iter_live_raws():
        if any(
            key.split(":", 1)[0] in STUDIO_OFFICIAL_SITES
            and isinstance(snap, Mapping)
            and any("総集編" in str(tag) for tag in snap.get("tags") or ())
            for key, snap in raw.items()
        ):
            found.add(metadata_id)
    return found


MOVIE_TARGETS["movie-q603-official-compilation"] = _q603_official_compilation


async def _q526_unbacked_birthday(repo: Repository, actor_ids: Sequence[int]) -> set[int]:
    """(fork, Q526) 库里生日只有只凭名字采用的页面写着、作品核对通过的页面写别的日期的演员."""
    confirmed: dict[int, set[str]] = {}
    for record in await repo.list_actor_identity_records():
        if record.evidence == Evidence.CONFIRMED:
            confirmed.setdefault(record.actor_id, set()).add(record.site)
    found: set[int] = set()
    for actor in await repo.get_actors(sorted(actor_ids)):
        assert actor.id is not None
        if actor.birthday is None:
            continue
        pages = {
            site: str(page.birthday)
            for site, raw in (actor.raw or {}).items()
            if (page := _stored_snapshot(raw)) is not None and page.birthday
        }
        evidence = dict.fromkeys(confirmed.get(actor.id, ()), Evidence.CONFIRMED)
        if library_birthday_unbacked(str(actor.birthday), pages, evidence):
            found.add(actor.id)
    return found


ACTOR_TARGETS["actor-q526-unbacked-birthday"] = _q526_unbacked_birthday


async def _b07_second_source_rename(repo: Repository, actor_ids: Sequence[int]) -> set[int]:
    """(fork, B-07) 现名是按单人作品时间自动改来的演员: 新名只有一个独立来源的要改回."""
    rows, _ = await repo.list_facet_dedup_reviews(
        statuses=[FacetDedupStatus.AUTO_MERGED], kind=FacetKind.ACTOR, limit=100_000
    )
    renamed = {
        r.decided_canonical
        for r in rows
        if len(r.names) == 2 and r.names[1] == r.decided_canonical and "单人作品 (含素人)" in r.reason
    }
    return {a.id for a in await repo.get_actors(sorted(actor_ids)) if a.id is not None and a.name in renamed}


ACTOR_TARGETS["actor-b07-second-source"] = _b07_second_source_rename


async def _q327_self_alias_pages(repo: Repository, actor_ids: Sequence[int]) -> set[int]:
    """(fork, Q327) 有一页只填空、这页带 DMM 女优编号、页面主名是只由本站 (同一来源组) 记过的别名的演员."""
    wanted = set(actor_ids)
    filled: dict[int, set[str]] = {}
    for record in await repo.list_actor_identity_records():
        if record.actor_id in wanted and (record.detail or {}).get(FILL_ONLY):
            filled.setdefault(record.actor_id, set()).add(record.site)
    found: set[int] = set()
    for actor in await repo.get_actors(sorted(filled)):
        if actor.id is None:
            continue
        raw = (actor.raw or {}).items()
        stored = {site: page for site, snapshot in raw if (page := _stored_snapshot(snapshot)) is not None}
        origins = known_name_origins(await repo.get_actor_aliases(actor.id), stored)
        for site in filled[actor.id]:
            page = stored.get(site)
            if page is None or not page.name or not (page.provider_ids or {}).get("fanza"):
                continue
            key = identity_key(page.name)
            origin = {s for alias, sites in origins.items() if identity_key(alias) == key for s in sites}
            if origin and all(source_group(s) == source_group(site) for s in origin):
                found.add(actor.id)
    return found


ACTOR_TARGETS["actor-q327-self-alias-dmm-page"] = _q327_self_alias_pages


async def _q565_films(repo: Repository, lineage: LineageStore, sources: SourcesStore | None) -> set[int]:
    """(fork, Q565 / Q560) 共演待审写着「单一来源」的片 (按现行规则重判)."""
    return await repo.costar_films_pending(("single_source",))


MOVIE_TARGETS["cast-q565-mentions"] = _q565_films


async def _q563_films(repo: Repository, lineage: LineageStore, sources: SourcesStore | None) -> set[int]:
    """(fork, Q563 / Q561) 共演待审写着「只有参考站」或资料页反证 (名字相近的在内) 的片."""
    return await repo.costar_films_pending(("reference_only", "page_counter"))


MOVIE_TARGETS["cast-q563-reference"] = _q563_films
MOVIE_TARGETS["cast-q563-same-checks"] = _q563_films
