import re
from collections.abc import Awaitable, Callable, Collection, Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import date, timedelta
from difflib import SequenceMatcher
from typing import TYPE_CHECKING, Any

import structlog
from sqlalchemy.sql.elements import ColumnElement
from sqlalchemy.sql.selectable import ScalarSelect
from sqlmodel import col, func, or_, select
from sqlmodel.ext.asyncio.session import AsyncSession

from ... import failures, operator_context  # (fork, Q336)
from ...aggregate.actor_dup import normalize_id  # (fork, Q494)
from ...aggregate.actor_identity import FILL_ONLY
from ...aggregate.actor_merge import costar_pieces, site_group
from ...aggregate.rescue import (
    ESTABLISHED_MIN_FILMS,
    INDEPENDENT_WORKS,
    NOT_ENOUGH_ALONE_GROUPS,
    CostarReason,
)
from ...crawlers.actor.film_numbers import expand_listed_numbers  # (fork)
from ...crawlers.cast_names import stored_cast_names  # (fork)
from ...crawlers.parsing import NumberMatch, fold_number, number_match
from ...enums import ActorGender, SiteName
from ...lineage import append_only as ao  # (fork, Q336)
from ...lineage import trigger as cast_trigger  # (fork, Q336)
from ...lineage.cast_changes import (  # (fork, Q336)
    CastChange,
    CastTrigger,
    ChangeKind,
    CostarTransition,
    CoverageGap,
    HighBasis,
    LowBasis,
    Reason,
    TriggerKind,
    costar_anchor,
    person_key,
    render_reason_text,
)
from ...observability import get_task_id  # (fork, Q336)
from ...parsing.actor_name import split_actor_aliases
from ...parsing.file_info import ContentType
from ...undo import staged  # (fork)
from ...utils.film_page_date import FILM_ENTRY_SITES, OTHER_FILM_SITES, other_film, same_entry
from ...utils.name_key import match_key
from ...version import get_version
from ..actor_film_index import actor_film_index
from ..actor_page_index import MERGED, actor_page_index, uncommitted_actor_rows  # (fork, Q494)
from ..models import (
    Actor,
    ActorAlias,
    ActorCorrection,
    ActorIdentityRecord,
    ActorSiteId,
    CostarRecord,
    CostarStatus,
    FacetKind,
    FacetRule,
    FacetRuleAction,
    Metadata,
    MetadataActor,
    SortOrder,
    metadata_number_predicate,
)
from ..repo_types import _utcnow
from ..review_sort import CostarSortField, order_clauses
from .actor_merge_memory import split_away_names  # (fork)
from .actor_page_claims import not_fill_only
from .base import RepositoryMixinBase, acquire_write_lock, chunks
from .orphans import prune_recorded, scan_orphans
from .ownership import library_numbers
from .review_record import ReviewRecord, reviewing  # (fork)

logger = structlog.get_logger()

NFO_SOURCE = str(SiteName.LOCAL_NFO)
"""``field_sources`` 里旧 NFO 的来源名."""

_DMM_ID_SITES = ("dmm", "r18dev")
"""女优编号是同一套的来源."""

APPROVED = "approved"
"""``ADOPTED`` 行的 ``reason``: 用户在待审里采纳的 (之后重刮必补, 不随整组替换删掉); 机器按规则补入的 ``reason`` 为空."""


PREVIOUSLY_LISTED = "previously_listed"
"""``reason``: 库里原来有、这次名单里没有、而来源快照列了的人. (fork) 已停产: 库里的旧值不是证据, 名单只由网上来源决定 (``find_extra_costars`` /
``judge_costar``); 存量行不再受保护, 下次刮削 / 共演重审时按现行规则重判 (同一人撤回, 其余按单一来源 / 多源口径)."""


_NUMBERED = re.compile(r"^(.*\D)(\d+)$")


def _neighbors(listed: Sequence[str], number: str | None) -> tuple[str, ...]:
    """(fork, Q336) 作品表里与 ``number`` 同前缀、在它两侧最近的已列番号 (下侧、上侧)."""
    target = _NUMBERED.match(fold_number(number)) if number else None
    if target is None:
        return ()
    prefix, own = target[1], int(target[2])
    below: tuple[int, str] | None = None
    above: tuple[int, str] | None = None
    for item in listed:
        found = _NUMBERED.match(fold_number(item))
        if found is None or found[1] != prefix:
            continue
        value = int(found[2])
        if value < own and (below is None or value > below[0]):
            below = (value, item)
        elif value > own and (above is None or value < above[0]):
            above = (value, item)
    return tuple(side[1] for side in (below, above) if side is not None)


def _next_basis(
    entry: Mapping[str, Any], row: CostarRecord, before: tuple[str, str | None, str | None] | None
) -> str | None:
    """(fork, Q336) 整组替换时这一行的依据: 条目给了就用; 没给而状态与原因都没变, 保留原有的."""
    if basis := entry.get("basis"):
        return basis
    if before is not None and before[:2] == (str(row.status), row.reason):
        return before[2]
    return None


def _transition(row: CostarRecord, before: tuple[str, str | None, str | None] | None) -> CostarTransition:
    """(fork, Q336)"""
    return CostarTransition(
        record_id=row.id,
        status_before=before[0] if before else None,
        status_after=str(row.status),
        reason_before=before[1] if before else None,
        reason_after=row.reason,
        basis=row.basis,
    )


def costar_change_trigger(origin: str, kind: TriggerKind) -> CastTrigger:
    """(fork, Q336) 共演记录状态变化的触发 (待审 / 重审 / 刮削没给触发时)."""
    task_id = get_task_id()
    operator = operator_context.or_current("manual")
    try:
        return cast_trigger.trigger_for_origin(origin, task_id=task_id, operator=operator)
    except NotImplementedError:  # S1 合入前
        return CastTrigger(kind=kind, task_id=task_id, operator=operator, refs={"origin": origin})


async def _commit_costar_decision(
    session: AsyncSession,
    keep: ReviewRecord,
    row: CostarRecord,
    status: CostarStatus,
    reason: str | None,
    verb: str,
) -> None:
    """(fork) 人定的一条共演决定: 改状态并记进修改记录 (提交事务). 结论没变的不记."""
    assert row.id is not None
    if (row.status, row.reason) != (status, reason):
        await keep.watch("costar_records", row.id)
    row.status = status
    row.reason = reason
    row.updated_at = _utcnow()
    session.add(row)
    number = (await session.exec(select(Metadata.number).where(col(Metadata.id) == row.metadata_id))).first()
    await keep.commit(f"共演待审{verb}: {number} {row.name}", "metadata", row.metadata_id)
    await session.refresh(row)


def _protected(row: CostarRecord) -> bool:
    """用户的决定 (撤回 / 采纳, 含采纳后来源已无): 整组替换时保留. (fork) 「原来在名单里、后来被去掉」的待审行不再保留: 库里的旧值不是证据."""
    return row.status is CostarStatus.REVOKED or row.reason == APPROVED


NO_LONGER_CONFLICT = "no_longer_conflict"
SUPERSEDED = "superseded"
UNREVOKED = "unrevoked"
"""(fork) 这些 ``reason`` 的 ``WITHDRAWN`` 行是历史: 不删, 也不挡之后重新待审."""
_HISTORY_REASONS = (NO_LONGER_CONFLICT, SUPERSEDED, UNREVOKED)


PROFILED_MIN_FILMS = 2
"""演员库里的人在库里至少出演这么多部影片, 才算「有作品」(只出演本片的实体可能就是这次刚建的占位)."""

_PROFILE_COLUMNS = ("birthday", "birthplace", "height", "bust", "waist", "hip", "cup", "overview", "tagline")


def _all_listed_later(site: str, snapshot: object, release: str | None, margin_days: int) -> bool:
    """(fork) 作品表只记番号不记日期, 同番号可能是别家的另一部片: 本片发行日比表里最早的作品还早 ``margin_days`` 天以上
    (设置 ``actor_scraping.costar_oldest_margin_days``) 时, 表里那个番号不会是本片.
    只对按时间分页的站 (``TIME_ORDERED_FILM_SITES``) 用; 没有发行日 / 最早日期时不判."""
    oldest = snapshot.get("films_oldest") if isinstance(snapshot, Mapping) else None
    if site not in TIME_ORDERED_FILM_SITES or not release or not isinstance(oldest, str):
        return False
    try:
        return date.fromisoformat(oldest[:10]) - date.fromisoformat(release) > timedelta(days=margin_days)
    except ValueError:
        return False


def _other_entry(snapshot: object, written: str, release: str | None, title: str | None) -> bool:
    """(fork, Q270) 资料页快照里这个番号那一条其实是另一部片 (``film_page_date.other_film``); 没存条目的不判."""
    entries = snapshot.get("film_entries") if isinstance(snapshot, Mapping) else None
    entry = entries.get(written) if isinstance(entries, Mapping) else None
    return other_film(entry, (release or "")[:10], title)


def _listed(snapshot: object) -> list[str]:
    """(fork) 演员快照作品表的番号, 「错号（正号）」拆成两个 (与 ``ActorMetadata.film_numbers`` 校验同一口径); 没有快照时为空."""
    numbers = snapshot.get("film_numbers") if isinstance(snapshot, Mapping) else None
    return expand_listed_numbers(n for n in numbers if isinstance(n, str)) if isinstance(numbers, list) else []


def actor_has_profile(actor: Actor) -> bool:
    """演员实体有资料项 (生日 / 出身 / 身高 / 三围 / 罩杯 / 简介 / 标语) 或头像: 不是只有一个名字的占位."""
    return bool(actor.image_urls) or any(
        getattr(actor, column, None) not in (None, "", []) for column in _PROFILE_COLUMNS
    )


def _kept_rows(
    rows: Sequence[CostarRecord], entries: Sequence[Mapping[str, Any]], entity_ids: Mapping[str, int] | None
) -> tuple[list[CostarRecord], list[CostarRecord]]:
    """(fork) 整组替换时不动的行: ``(用户决定过的, 结过案而来源与写法没变的待审)``."""
    kept = [r for r in rows if _protected(r)]
    closed = [
        r
        for r in rows
        if r.status is CostarStatus.WITHDRAWN
        and r.reason not in _HISTORY_REASONS
        and any(
            e["status"] == CostarStatus.PENDING.value
            and _same_person(r.name, e["name"], entity_ids)
            and sorted(r.sources) == sorted(e.get("sources", ()))
            and dict(r.written) == dict(e.get("written", {}))
            for e in entries
        )
    ]
    return kept, closed


def pending_costar_changes(
    rows: Sequence[CostarRecord],
    entries: Sequence[Mapping[str, Any]],
    entity_ids: Mapping[str, int] | None = None,
    unavailable: Collection[str] = (),
) -> list[str]:
    """(fork) 按 ``entries`` 整组替换后待审的共演与库里现在的差别 (``+名字|原因`` 多出的, ``-名字|原因`` 没了的; 名字按 ``match_key`` 比).

    这次完全没判到的人 (``entries`` 里没有他), 来源有 ``unavailable`` (这次没取到) 的、或出自旧 NFO 比对的 (``duplicate_suspect``) 不算没了."""
    kept, closed = _kept_rows(rows, entries, entity_ids)
    have = {(match_key(r.name), r.reason): r for r in rows if r.status is CostarStatus.PENDING and not _protected(r)}
    want = {
        (match_key(str(e["name"])), e.get("reason")): str(e["name"])
        for e in entries
        if e["status"] == CostarStatus.PENDING.value
        and not any(_same_person(r.name, e["name"], entity_ids) for r in (*kept, *closed))
    }
    out = [f"+{name}|{key[1] or ''}" for key, name in want.items() if key not in have]
    for key, row in have.items():
        if key in want:
            continue
        judged = any(_same_person(row.name, e["name"], entity_ids) for e in entries)
        if not judged and (row.reason == str(CostarReason.DUPLICATE_SUSPECT) or set(row.sources) & set(unavailable)):
            continue
        out.append(f"-{row.name}|{row.reason or ''}")
    return sorted(out)


def _keys(name: str) -> set[str]:
    return {key for piece in costar_pieces(name) if (key := match_key(piece))}


def _same_person(a: str, b: str, entity_ids: Mapping[str, int] | None = None) -> bool:
    """名字是不是同一个人 (规范名与括号别名、繁简折叠; 给了 ``entity_ids`` 时再看演员库里是不是同一个实体): 用户决定过的行按它去重, 不因换了写法再多一行.

    括号里的注记 (``仮名``、年龄之类, ``aggregate.actor_merge.is_alias_note``) 不算别名, 与聚合里找共演的口径一致:
    ``ひな（仮名）`` 与 ``ゆい（仮名）`` 是两个人. (fork) ``entity_ids`` (名字 -> 演员 id, 展示名或唯一别名命中, ``actor_ids_by_name``):
    两个名字命中同一个演员实体就是同一个人, 不只比写法 (一ノ瀬もも 是 百田くるみ 的别名)."""
    if _keys(a) & _keys(b):
        return True
    return entity_ids is not None and a in entity_ids and b in entity_ids and entity_ids[a] == entity_ids[b]


_DENIED = frozenset({"suspect", "foreign"})
"""(fork) 站点结果判成「不是这个人」的处置: 有这样的结果时, 放行未核对 (``unchecked``) 的站的作品列表不当证据."""

PROVIDER_ID_MIN_SITES = 2
"""``provider_ids`` 当强证据至少要有几个独立站的 id 相同."""
_NAME_KEYED_PROVIDERS = frozenset({"gfriends"})
"""``provider_ids`` 里用名字当 id 的站 (不是站点自己的实体 id): 不算独立证据, 也不算矛盾."""


def provider_ids_same_person(a: Mapping[str, Any] | None, b: Mapping[str, Any] | None) -> bool:
    """两个演员实体的 ``provider_ids`` 能不能当「同一人」的强证据 (``provider_id``).

    ``provider_ids`` 与别名一样来自按名字或别名搜到的演员页快照, 单独一个站的 id 相同强度不比别名表高 (开发库里的例子: 久宝ななえ 与
    天海しおり 共用 avbase 3424, minnano 却不同). 所以要同时满足: 两个实体都有 id 的站, id 必须相同 (任何一站矛盾就不算);
    且至少有 ``PROVIDER_ID_MIN_SITES`` 个独立站的 id 相同. 达不到的降级为疑似 (记共演待审), 由人确认.
    """
    ids_a = {k: str(v) for k, v in (a or {}).items() if v and k not in _NAME_KEYED_PROVIDERS}
    ids_b = {k: str(v) for k, v in (b or {}).items() if v and k not in _NAME_KEYED_PROVIDERS}
    common = ids_a.keys() & ids_b.keys()
    if any(ids_a[k] != ids_b[k] for k in common):
        return False
    return len(common) >= PROVIDER_ID_MIN_SITES


TIME_ORDERED_FILM_SITES: frozenset[str] = frozenset({"avbase", "javdb", "javdatabase"})
"""作品表按发行日从新到旧分页取回的资料站: 取回的部分覆盖「最早日 ~ 取回日」之间的全部作品, 缺一部可作反证."""
HAND_EDITED_FILM_SITES: frozenset[str] = frozenset({"sougouwiki", "avwiki_perfect"})
"""作品表由编辑者手录的站: 页面解析得再完整 (``films_complete``) 也不等于站点收齐了这位演员的作品, 缺一部不作反证."""


def _same_day_and_title(snap: object, release: str, title: str | None) -> bool:
    """(fork) 资料页快照里有一部同一天发行、片名相近的作品."""
    if not release or not title or not isinstance(snap, Mapping):
        return False
    ours = match_key(title)
    for other, day in (snap.get("film_dates") or {}).items():
        key = match_key(str(other))
        if (
            str(day)[:10] == release
            and key
            and (key in ours or ours in key or SequenceMatcher(None, key, ours).ratio() >= 0.6)
        ):
            return True
    return False


_REREAD_SITES = (str(SiteName.AVWIKI_PERFECT),)
"""(fork) 旧版解析会把别的作品的人认到本片上、要按现行解析重读过才单独作数的资料页 (快照记 ``film_costars_read``)."""


def _unread(actor: Actor, site: str) -> bool:
    return not ((actor.raw or {}).get(site) or {}).get("film_costars_read")


_WAITING_FOR_LIST = ("mirror_unchecked", "identity_ambiguous")

ERA_GAP_YEARS = 10
"""(fork) 本片发行比她库里别的片 (不含资料页补进的) 最晚一部还晚这么多年以上: 年代对不上, 页面列的多半是同号的另一部."""

PAGE_ADDED = "actor_pages"
"""(fork) ``ADOPTED`` 行的 ``reason``: 影片来源都没列, 只凭演员资料页补进名单."""


def page_listed() -> ColumnElement[bool]:
    """(fork) 名单里只凭演员资料页补进的人: ``ADOPTED`` 的, 和当初这样补进、后来认不出页面条目或有反证而撤下在等人定的 (Q517、Q567)."""
    added = (col(CostarRecord.status) == CostarStatus.ADOPTED) & (col(CostarRecord.reason) == PAGE_ADDED)
    return or_(added, col(CostarRecord.reason) == CostarReason.PAGE_UNMATCHED_LISTED)


def _era_gap(release: str, others: Iterable[str]) -> int:
    """``release`` 比 ``others`` 里最晚的发行日晚了几整年; 不到 ``ERA_GAP_YEARS`` 或没有日期时为 0."""
    newest = max((day[:10] for day in others if day), default="")
    if not release[:4].isdigit() or not newest[:4].isdigit():
        return 0
    years = int(release[:4]) - int(newest[:4]) - (release[5:10] < newest[5:10])
    return years if years >= ERA_GAP_YEARS else 0


def page_added_names() -> ScalarSelect[str]:
    """(fork) 相关子查询: 外层这部影片里只凭演员资料页补进名单的名字 (JSON 数组; 没有是 ``[]``)."""
    return (
        select(func.json_group_array(col(CostarRecord.name)))
        .where(col(CostarRecord.metadata_id) == col(Metadata.id), page_listed())
        .scalar_subquery()
    )


def is_among(name: str, spellings: Collection[str]) -> bool:
    """(fork) ``name`` 是不是这些写法里的某一个."""
    return bool(_keys(name) & {key for spelling in spellings for key in _keys(spelling)})


async def page_added_films(session: AsyncSession, names: Collection[str]) -> dict[int, str]:
    """(fork) 这些名字 (同一位演员的展示名与别名) 只凭演员资料页被补进名单的影片: 影片 id -> 番号. 用户采纳过的不算."""
    keys = {key for name in names for key in _keys(name)}
    stmt = (
        select(col(CostarRecord.metadata_id), col(CostarRecord.name), col(Metadata.number))
        .join(Metadata, col(Metadata.id) == col(CostarRecord.metadata_id))
        .where(page_listed())
    )
    return {int(film): str(number) for film, name, number in (await session.exec(stmt)).all() if _keys(name) & keys}


async def _studio_spellings(session: AsyncSession) -> dict[str, list[str]]:
    """(fork) 片商 -> 别名规则指到它的各种写法."""
    stmt = select(col(FacetRule.source_name), col(FacetRule.target_name)).where(
        col(FacetRule.kind) == FacetKind.STUDIO, col(FacetRule.action) == FacetRuleAction.ALIAS
    )
    out: dict[str, list[str]] = {}
    for source, target in (await session.exec(stmt)).all():
        if target:
            out.setdefault(target, []).append(source)
    return out


def _provider_pairs(actor: Actor) -> list[tuple[str, str]]:
    """(fork) 能认人的 ``provider_ids``: (站, 编号), 不含拿名字当编号的站与空值."""
    return [
        (site, person)
        for site, person in (actor.provider_ids or {}).items()
        if site not in _NAME_KEYED_PROVIDERS and person
    ]


async def _provider_kin(session: AsyncSession, actors: Iterable[Actor]) -> dict[tuple[str, str], set[int]]:
    """(fork) 这些演员的 ``provider_ids`` 各自还记在哪几位演员身上: (站, 编号) -> 演员 id (含本人).

    (fork, Q494) 先经演员页面索引反查出候选演员, 只读这些行, 不整表扫 ``actors`` (``json_extract`` 没有索引)."""
    wanted: dict[str, set[str]] = {}
    for actor in actors:
        for site, person in _provider_pairs(actor):
            wanted.setdefault(site, set()).add(person)
    if not wanted:
        return {}
    index = actor_page_index(session)
    await session.flush()
    candidates = uncommitted_actor_rows(session)  # 索引只认提交过的写入: 本事务里改过的行一并读
    unindexed: list[ColumnElement[bool]] = []  # 归一后为空的编号索引里没有, 照旧按值查
    for site, persons in wanted.items():
        for person in persons:
            if norm := normalize_id(site, person):
                candidates |= await index.owners(session, MERGED, {site: norm})
            else:
                unindexed.append(func.json_extract(col(Actor.provider_ids), f'$."{site}"') == person)
    columns = select(col(Actor.id), col(Actor.provider_ids))
    statements = [columns.where(col(Actor.id).in_(batch)) for batch in chunks(sorted(candidates))]
    if unindexed:
        statements.append(columns.where(or_(*unindexed)))
    rows = [row for stmt in statements for row in (await session.exec(stmt)).all()]
    out: dict[tuple[str, str], set[int]] = {}
    for actor_id, ids in rows:
        for site, persons in wanted.items():
            person = (ids or {}).get(site)
            if isinstance(person, str | int | float) and person in persons and actor_id is not None:
                out.setdefault((site, person), set()).add(actor_id)
    return out


async def _kin(
    session: AsyncSession,
    actor: Actor,
    names: Collection[str],
    provider_kin: Mapping[tuple[str, str], Collection[int]],
) -> tuple[str, ...]:
    """(fork) 别名或站点编号和她重合的另外几位演员 (展示名). ``provider_kin`` 是 ``_provider_kin`` 的结果 (要含她)."""
    found: set[int] = set()
    stmt = select(col(ActorSiteId.site), col(ActorSiteId.site_person_id)).where(col(ActorSiteId.actor_id) == actor.id)
    for site, person in (await session.exec(stmt)).all():
        same = select(col(ActorSiteId.actor_id)).where(
            col(ActorSiteId.site) == site, col(ActorSiteId.site_person_id) == person
        )
        found.update((await session.exec(same)).all())
    for pair in _provider_pairs(actor):
        found.update(provider_kin.get(pair, ()))
    for batch in chunks(list(names)):
        found.update(
            (await session.exec(select(col(ActorAlias.actor_id)).where(col(ActorAlias.name).in_(batch)))).all()
        )
    found.discard(actor.id or 0)
    stmt = select(col(Actor.name)).where(col(Actor.id).in_(sorted(found)))
    return tuple(sorted((await session.exec(stmt)).all()))


def _page_confirmed(record: ActorIdentityRecord, self_proving: Collection[str]) -> bool:
    """(fork) 这条身份记录能不能撑着自动补人: ``confirmed``, 且作品重合不是只有 ``self_proving`` 里的片 (本片与只凭资料页补进来的片)."""
    if record.evidence != "confirmed":
        return False
    matched = [fold_number(str(n)) for n in (record.detail or {}).get("matched_numbers") or []]
    return not (matched and record.common_films <= len(matched) and set(matched) <= set(self_proving))


@dataclass(frozen=True)
class CostarRow:
    record: CostarRecord
    number: str
    title: str | None


type FilmPageRow = tuple[
    str,
    tuple[str, ...],
    tuple[str, ...],
    bool,
    str,
    tuple[str, ...],
    tuple[str, ...],
    int,
    str,
    bool,
    str,
    tuple[str, ...],
    bool,
    tuple[str, ...],
    str,
    str,
    tuple[str, ...],
    tuple[str, ...],
    tuple[str, ...],
]
"""(fork) 依次是 ``cast_ruling.PagePerson`` 的各项: 展示名, 站, 展示名与别名, 早于出道, 谁的页面写她共演 (只有线索行非空), 身份核对过的站,
她页面上本片条目写的共演者, 本片比她库里别的片晚了多少年 (不到
``ERA_GAP_YEARS`` 记 0), 生日, 她页面上有没有发行日与片名都和本片一致的作品; 第 11 项非空 = 另一部同番号片里的人 (哪一条), 页面还没按现行解析重读过的站,
本片名单上是不是已有她 (只凭资料页补进的), 本片条目写的日期, 她库里其它作品最早与最晚的发售日, 这些作品的片商 (含全部写法), 别名或站点编号
和她重合的演员, 列本片的那几页自己写的主名与别名."""


def _own_page_names(raw: Mapping[str, Any] | None, sites: Collection[str]) -> tuple[str, ...]:
    """(fork) 这几个站的演员页自己写的主名与别名 (演员库的展示名与别名是并过的, 页面认错人时对不上页面本身)."""
    found: list[str] = []
    for site in sorted(sites):
        page = (raw or {}).get(site)
        if isinstance(page, Mapping):
            found += [str(n) for n in (page.get("name"), *(page.get("aliases") or [])) if n]
    return tuple(dict.fromkeys(found))


class CostarsRepoMixin(RepositoryMixinBase):
    if TYPE_CHECKING:

        async def actor_ids_by_name(self, names: Collection[str]) -> dict[str, int]: ...

    async def replace_costar_records(
        self,
        metadata_id: int,
        entries: Sequence[Mapping[str, Any]],
        entity_ids: Mapping[str, int] | None = None,
        *,
        summaries: Mapping[str, str] | None = None,
        trigger: CastTrigger | None = None,
    ) -> None:
        """这部的共演处置记录整组替换 (``ScrapeHandler`` 写库之后调用): 每次刮削按当时的 raw 重算; 用户决定过的行 (撤回 / 采纳) 保留, 同一人的新行不再写.

        (fork) 「同一人」按演员库实体 / 别名判 (``_same_person``, ``entity_ids`` 是调用方查好的名字 -> 演员 id), 不只比写法; 「库里原来有、这次被去掉」的待审行 (``previously_listed``) 不再保留或产生.

        (fork, Q336) 提交后状态变了 (含新建) 的行各记一条 ``costar_status`` (``trigger`` 是这次刮削的触发); ``summaries`` (名字 -> 依据摘要) 只写给
        新建或状态 / 原因变了、且自己没有依据的行; 状态与原因都没变的行, 来的依据为空时保留原有的."""
        version = get_version()
        async with self._write_session() as session, staged(session) as records:
            await acquire_write_lock(session)
            rows = (await session.exec(select(CostarRecord).where(col(CostarRecord.metadata_id) == metadata_id))).all()
            # (fork) 结过案 (``withdrawn``) 而来源与写法没变的待审不重新挂: 原行留着; 来源变了按新判定写
            kept, closed = _kept_rows(rows, entries, entity_ids)
            kept += closed
            stale = {r.name: r for r in rows if not _protected(r) and r not in closed}
            dropped_names = set(stale)
            previous = {r.id: (str(r.status), r.reason, r.basis) for r in rows}  # (fork, Q336)
            touched: list[CostarRecord] = []  # (fork, Q336)
            now = _utcnow()
            for entry in entries:
                held = next((r for r in kept if _same_person(r.name, entry["name"], entity_ids)), None)
                if held is not None:
                    if entry.get("reason") == APPROVED and held.status is not CostarStatus.REVOKED:
                        # 采纳过的行: 这次能不能补进名单 (``ADOPTED`` / ``SOURCE_GONE``) 与来源随最新一次刮削更新
                        held.status = CostarStatus(entry["status"])
                        held.sources = list(entry.get("sources", ()))
                        held.groups = list(entry.get("groups", ()))
                        held.written = dict(entry.get("written", {}))
                        held.basis = _next_basis(entry, held, previous.get(held.id))  # (fork, Q336)
                        held.code_version = version
                        held.updated_at = now
                        session.add(held)
                        touched.append(held)
                    continue
                row = stale.pop(entry["name"], None) or CostarRecord(
                    metadata_id=metadata_id, name=entry["name"], status=CostarStatus.PENDING, created_at=now
                )
                row.status = CostarStatus(entry["status"])
                row.reason = entry.get("reason")
                row.sources = list(entry.get("sources", ()))
                row.groups = list(entry.get("groups", ()))
                row.written = dict(entry.get("written", {}))
                row.basis = _next_basis(entry, row, previous.get(row.id))  # (fork, Q336)
                row.code_version = version
                row.updated_at = now
                session.add(row)
                touched.append(row)
            # (fork) 本次没有的旧行不删: 记撤回并写明原因
            for row in stale.values():
                if row.status is CostarStatus.WITHDRAWN:
                    continue
                replaced = any(_same_person(row.name, e["name"], entity_ids) for e in entries)
                row.status = CostarStatus.WITHDRAWN
                row.reason = SUPERSEDED if replaced else NO_LONGER_CONFLICT
                row.updated_at = now
                session.add(row)
                touched.append(row)
            # (fork, Q336) 新建或状态 / 原因变了、还没有依据的行写一句摘要; 状态变了的行记下前后
            for row in touched:
                before = previous.get(row.id) if row.id is not None else None
                changed = before is None or before[:2] != (str(row.status), row.reason)
                if changed and not row.basis and summaries and (text := summaries.get(row.name)):
                    row.basis = text
                    session.add(row)
            await session.flush()
            transitions = [
                (metadata_id, row.name, _transition(row, previous.get(row.id)))
                for row in touched
                if (before := previous.get(row.id)) is None or before[0] != str(row.status)
            ]
            if dropped_names:
                # (fork) 这些待审行挡着的演员 (写入影片时名单换掉的旧名字, 例如被旧规则拆坏的写法) 现在没有人护着了: 按空条目清理, 判定与影片写入后的局部清理一致
                scans = await scan_orphans(
                    session, [FacetKind.ACTOR], only={FacetKind.ACTOR: dropped_names}, keep_scraped_actors=True
                )
                if any(scan.items for scan in scans):
                    number = (
                        await session.exec(select(Metadata.number).where(col(Metadata.id) == metadata_id))
                    ).first()
                    context = f"{number} 共演处置时清掉" if number else "共演处置时清掉"
                    await prune_recorded(session, scans, records, context=context, number=number)
            await records.commit()
        if transitions:  # (fork, Q336)
            await self.note_costar_transitions(
                transitions,
                reason=Reason.COSTAR_RECOMPUTED,
                trigger=trigger or costar_change_trigger("scrape", TriggerKind.SCRAPE),
                entity_ids=entity_ids,
            )

    async def note_costar_restored(self, restored: Sequence[tuple[Mapping[str, Any], Mapping[str, Any]]]) -> None:
        """(fork) 从修改记录放回的共演决定 (放回前, 放回后的行) 记进第二层的演员表改动."""
        transitions: list[tuple[int, str, CostarTransition]] = []
        for before, after in restored:
            row = await self.get_costar_record(after["id"])
            if row is None:
                continue
            was = (str(CostarStatus[before["status"]]), before["reason"], row.basis)
            if was[:2] != (str(row.status), row.reason):
                transitions.append((row.metadata_id, row.name, _transition(row, was)))
        if transitions:
            await self.note_costar_transitions(
                transitions,
                reason=Reason.COSTAR_DECIDED,
                trigger=costar_change_trigger("costar_decision", TriggerKind.COSTAR_DECISION),
            )

    async def note_costar_transitions(
        self,
        transitions: Sequence[tuple[int, str, CostarTransition]],
        *,
        reason: Reason,
        trigger: CastTrigger,
        entity_ids: Mapping[str, int] | None = None,
        detail: str | None = None,
    ) -> None:
        """(fork, Q336) 共演记录状态变化 (影片 id, 名字, 前后) 记进第二层的演员表改动; 提交成功后调. 任何失败只记 error, 不挡业务."""
        # 在函数里导入: ``lineage.runtime`` 带进 ``lineage/store.py``, 仓库层在模块层导入它会成环
        from ...lineage import runtime as lineage_runtime

        try:
            names = [name for _, name, _ in transitions]
            ids = {**await self.actor_ids_by_name(names), **(entity_ids or {})}
            films: dict[int, tuple[str, str, tuple[str, ...]]] = {}
            groups: dict[tuple[int, str], Sequence[str]] = {}  # (fork, Q462)
            async with self._session() as session:
                for metadata_id in dict.fromkeys(mid for mid, _, _ in transitions):
                    meta = await session.get(Metadata, metadata_id)
                    if meta is None:
                        continue
                    films[metadata_id] = (meta.number, meta.variant or "", tuple(meta.actors))
                    rows = await session.exec(select(CostarRecord).where(col(CostarRecord.metadata_id) == metadata_id))
                    groups |= {(metadata_id, row.name): list(row.groups) for row in rows.all()}
            decided_by = trigger.operator or operator_context.or_current("manual")
            now = ao.now_iso()
            changes: list[CastChange] = []
            for metadata_id, name, costar in transitions:
                if metadata_id not in films:
                    continue
                number, variant, listed = films[metadata_id]
                actor_id = ids.get(name)
                # (fork, Q462) 三条写记录的路径都带站点组: 任务清理后也要查得回当时是哪些组
                site_groups = f"站点组：{'、'.join(groups.get((metadata_id, name), ())) or '无'}"
                text = render_reason_text(
                    reason,
                    status_before=costar.status_before or "无记录",
                    status_after=costar.status_after,
                    decided_by=decided_by,
                    detail=f"{detail or costar.reason_after or '状态变化'}；{site_groups}",
                )
                if reason is Reason.COSTAR_DECIDED:  # 模板里没有 {detail}: 它和补记共用, 站点组接在后面
                    text = f"{text}；{site_groups}"
                changes.append(
                    CastChange(
                        metadata_id=metadata_id,
                        number=number,
                        variant=variant,
                        change=ChangeKind.COSTAR_STATUS,
                        person=name,
                        person_key=person_key(name, actor_id),
                        actor_id=actor_id,
                        before_list=listed,
                        after_list=listed,
                        reason=reason,
                        reason_text=text,
                        signal=costar.reason_after,
                        costar=costar,
                        triggered_by=trigger,
                        task_id=trigger.task_id,
                        occurred_at=now,
                        anchor=costar_anchor(costar.status_before, costar.status_after, now),
                        source="costar",
                        decided_by=decided_by,
                    )
                )
            await lineage_runtime.record_cast_changes(changes)
        except Exception as exc:
            logger.error("costar status record failed", exc_info=True)
            failures.lost("cast_changes", "演员表改动记录没写进第二层", exc)

    async def get_movie_cast_members(self, metadata_id: int) -> list[tuple[str, int | None]]:
        """(fork, Q336) 库里这部片的演员名单 (按名单顺序), 每个写法带它连着的演员 id (对不上连接的为 ``None``); 只读."""
        async with self._session() as session:
            meta = await session.get(Metadata, metadata_id)
            if meta is None:
                return []
            linked = dict(
                (
                    await session.exec(
                        select(col(Actor.name), col(Actor.id))
                        .join(MetadataActor, col(MetadataActor.actor_id) == col(Actor.id))
                        .where(col(MetadataActor.metadata_id) == metadata_id)
                    )
                ).all()
            )
            if ids := [i for i in linked.values() if i is not None]:
                rows = await session.exec(
                    select(col(ActorAlias.name), col(ActorAlias.actor_id)).where(col(ActorAlias.actor_id).in_(ids))
                )
                for alias, actor_id in rows.all():
                    if alias in meta.actors:
                        linked.setdefault(alias, actor_id)
            return [(name, linked.get(name)) for name in meta.actors]

    async def _note_costar_decision(self, row: CostarRecord, before: tuple[str, str | None, str | None]) -> None:
        """(fork, Q336) 人 (界面 / 脚本) 在共演待审里定的: 状态或原因变了才记."""
        if before[:2] == (str(row.status), row.reason):
            return
        await self.note_costar_transitions(
            [(row.metadata_id, row.name, _transition(row, before))],
            reason=Reason.COSTAR_DECIDED,
            trigger=costar_change_trigger("costar_decision", TriggerKind.COSTAR_DECISION),
        )

    async def actor_strong_links(self, pairs: Sequence[tuple[str, str]]) -> dict[tuple[str, str], str]:
        """两个名字是不是「同一人」的强证据 (只读): 只靠别名表或比对键撞上的不算.

        - ``provider_id``: 两个名字各自命中的演员实体 (展示名或别名) 不是同一个, 但 ``provider_ids`` 达到强证据的口径 (``provider_ids_same_person``: 没有任何站矛盾、至少两个独立站相同, 库里的重复实体);
        - ``identity_record``: 一个实体有身份核对通过 (``accepted`` 且作品证据 ``confirmed``) 的站点结果, 那个站点结果里的名字 / 别名有另一个名字.
        返回 (名字甲, 名字乙) -> 依据 (两种都有取 ``provider_id``); 没有强证据的组合不在结果里.
        """
        names = list(dict.fromkeys(n for pair in pairs for n in pair if n))
        if not names:
            return {}
        hits: dict[str, dict[int, Actor]] = {}
        async with self._session() as session:
            for batch in chunks(names):
                for actor in (await session.exec(select(Actor).where(col(Actor.name).in_(batch)))).all():
                    if actor.id is not None:
                        hits.setdefault(actor.name, {})[actor.id] = actor
                stmt = (
                    select(ActorAlias.name, Actor)
                    .join(Actor, col(Actor.id) == col(ActorAlias.actor_id))
                    .where(col(ActorAlias.name).in_(batch))
                )
                for alias, actor in (await session.exec(stmt)).all():
                    if actor.id is not None:
                        hits.setdefault(alias, {})[actor.id] = actor
            ids = sorted({i for found in hits.values() for i in found})
            accepted: dict[int, set[str]] = {}
            for batch in chunks(ids):
                rows = await session.exec(
                    select(ActorIdentityRecord).where(
                        col(ActorIdentityRecord.actor_id).in_(batch),
                        col(ActorIdentityRecord.status) == "accepted",
                        col(ActorIdentityRecord.evidence) == "confirmed",
                    )
                )
                for record in rows.all():
                    accepted.setdefault(record.actor_id, set()).add(record.site)

        def snapshot_keys(actor: Actor) -> set[str]:
            keys: set[str] = set()
            raw = actor.raw if isinstance(actor.raw, Mapping) else {}
            for site in accepted.get(actor.id or 0, ()):
                snap = raw.get(site)
                if not isinstance(snap, Mapping):
                    continue
                for value in (snap.get("name"), *(snap.get("aliases") or [])):
                    if isinstance(value, str) and (key := match_key(value)):
                        keys.add(key)
            return keys

        out: dict[tuple[str, str], str] = {}
        for a, b in pairs:
            kind = ""
            for ea in hits.get(a, {}).values():
                for eb in hits.get(b, {}).values():
                    if ea.id == eb.id:
                        continue
                    if provider_ids_same_person(ea.provider_ids, eb.provider_ids):
                        kind = "provider_id"
            if not kind:
                for found, other in ((hits.get(a, {}), b), (hits.get(b, {}), a)):
                    if any(match_key(other) in snapshot_keys(e) for e in found.values()):
                        kind = "identity_record"
            if kind:
                out[(a, b)] = kind
        return out

    async def films_waiting_for_cast_list(self, site: str) -> list[tuple[str, ContentType, str]]:
        """(fork) 有共演待审因为没拿到 ``site`` 的名单而定不下 (``mirror_unchecked`` / 官方只写名 ``identity_ambiguous``)、
        快照里也没有它的名单的影片 ``(番号, 类型, 版本)``; 弃置的不算."""
        async with self._session() as session:
            rows = (
                await session.exec(
                    select(Metadata)
                    .join(CostarRecord, col(CostarRecord.metadata_id) == col(Metadata.id))
                    .where(
                        col(CostarRecord.status) == CostarStatus.PENDING,
                        col(CostarRecord.reason).in_(_WAITING_FOR_LIST),
                        col(Metadata.discarded_at).is_(None),
                    )
                    .order_by(col(Metadata.number))
                    .distinct()
                )
            ).all()
        return [
            (m.number, m.content_type, m.variant or "")
            for m in rows
            if not (((m.raw or {}).get(site) or {}).get("actors"))
        ]

    async def list_costar_records(self, metadata_id: int) -> list[CostarRecord]:
        """这部的共演处置记录: 先待审、已补入, 再撤回的."""
        async with self._session() as session:
            rows = await session.exec(
                select(CostarRecord).where(col(CostarRecord.metadata_id) == metadata_id).order_by(col(CostarRecord.id))
            )
            return sorted(
                rows.all(), key=lambda r: (r.status is CostarStatus.REVOKED, r.status is CostarStatus.ADOPTED)
            )

    async def list_costar_rows(
        self,
        *,
        status: CostarStatus | None,
        offset: int,
        limit: int,
        metadata_id: int | None = None,
        sort: CostarSortField | None = None,
        order: SortOrder | None = None,
    ) -> tuple[list[CostarRow], int]:
        """跨片的共演处置记录 (待审列表用), 默认按影片番号与记录 id 排, ``sort`` 给定时按所选字段; 返回 (本页, 总数)."""
        base = select(CostarRecord, Metadata.number, Metadata.title).join(
            Metadata, col(Metadata.id) == col(CostarRecord.metadata_id)
        )
        count = select(func.count()).select_from(CostarRecord)
        if status is not None:
            base = base.where(col(CostarRecord.status) == status)
            count = count.where(col(CostarRecord.status) == status)
        if metadata_id is not None:
            base = base.where(col(CostarRecord.metadata_id) == metadata_id)
            count = count.where(col(CostarRecord.metadata_id) == metadata_id)
        async with self._session() as session:
            total = (await session.exec(count)).one()
            clauses = order_clauses(
                {
                    CostarSortField.NUMBER: [col(Metadata.number)],
                    CostarSortField.NAME: [col(CostarRecord.name)],
                    CostarSortField.SOURCES: [func.json_array_length(col(CostarRecord.sources))],
                    CostarSortField.REASON: [col(CostarRecord.reason)],
                    CostarSortField.UPDATED_AT: [col(CostarRecord.updated_at)],
                },
                sort,
                order,
                [col(Metadata.number), col(CostarRecord.id)],
            )
            rows = await session.exec(base.order_by(*clauses).offset(offset).limit(limit))
            return [CostarRow(r, number, title) for r, number, title in rows.all()], total

    async def get_costar_record(self, record_id: int) -> CostarRecord | None:
        async with self._session() as session:
            return await session.get(CostarRecord, record_id)

    async def revoked_costar_names(self, metadata_id: int) -> list[str]:
        """用户撤回过的补入共演 (重刮不再补)."""
        return await self._costar_names(metadata_id, CostarStatus.REVOKED)

    async def costar_films_basis_contains(self, text: str) -> set[int]:
        """(fork) 有一条共演记录的依据里含 ``text`` 的影片."""
        async with self._session() as session:
            rows = await session.exec(
                select(col(CostarRecord.metadata_id)).where(col(CostarRecord.basis).contains(text))
            )
            return set(rows.all())

    async def costar_films_pending(self, reasons: Collection[str]) -> set[int]:
        """(fork) 有这几类原因的共演待审的影片."""
        async with self._session() as session:
            rows = await session.exec(
                select(col(CostarRecord.metadata_id)).where(
                    col(CostarRecord.status) == CostarStatus.PENDING, col(CostarRecord.reason).in_(sorted(reasons))
                )
            )
            return set(rows.all())

    async def approved_costar_names(self, metadata_id: int) -> list[str]:
        """用户在待审里采纳的共演 (重刮时来源里有他就补进名单)."""
        async with self._session() as session:
            rows = await session.exec(
                select(col(CostarRecord.name)).where(
                    col(CostarRecord.metadata_id) == metadata_id,
                    col(CostarRecord.status).in_([CostarStatus.ADOPTED, CostarStatus.SOURCE_GONE]),
                    col(CostarRecord.reason) == APPROVED,
                )
            )
            return list(rows.all())

    async def _costar_names(self, metadata_id: int, status: CostarStatus) -> list[str]:
        async with self._session() as session:
            rows = await session.exec(
                select(col(CostarRecord.name)).where(
                    col(CostarRecord.metadata_id) == metadata_id, col(CostarRecord.status) == status
                )
            )
            return list(rows.all())

    async def set_costar_decision(
        self,
        record_id: int,
        decision: CostarStatus,
        *,
        pending_name: str | None = None,
        pending_only: bool = False,
        batch: str | None = None,
    ) -> CostarRecord | None:
        """用户对一条记录的决定: ``REVOKED`` 撤回 / ``ADOPTED`` 采纳 (记 ``reason=approved``, 下次重刮补进名单). 记录不存在返回空.

        (fork) 批量处理在写锁内复核: ``pending_only`` 时记录不是待审就不动; ``pending_name`` (整组处理) 还要求在这个名字下.
        不动时返回空. 决定记进修改记录, 可放回待审; 批量操作给同一个 ``batch`` 就能整批放回.
        """
        if decision is CostarStatus.PENDING:
            raise ValueError("pending is not a decision")
        async with self._write_session() as session, reviewing(session, "review_costar", batch=batch) as keep:
            await acquire_write_lock(session)
            row = await session.get(CostarRecord, record_id)
            if row is None:
                return None
            if (pending_only or pending_name is not None) and row.status is not CostarStatus.PENDING:
                return None  # (fork)
            if pending_name is not None and row.name != pending_name:
                return None  # (fork)
            before = (str(row.status), row.reason, row.basis)  # (fork, Q336)
            adopted = decision is CostarStatus.ADOPTED
            await _commit_costar_decision(
                session, keep, row, decision, APPROVED if adopted else None, "采纳" if adopted else "撤回"
            )
        await self._note_costar_decision(row, before)  # (fork, Q336)
        return row

    async def revoke_costar(self, metadata_id: int, name: str) -> bool:
        """按名字撤回一条共演记录 (已补入或待审): 置为 ``REVOKED``; 下次重刮不再补这个人. 记录不存在返回假."""
        async with self._write_session() as session, reviewing(session, "review_costar") as keep:  # (fork)
            await acquire_write_lock(session)
            row = (
                await session.exec(
                    select(CostarRecord).where(
                        col(CostarRecord.metadata_id) == metadata_id, col(CostarRecord.name) == name
                    )
                )
            ).first()
            if row is None:
                return False
            before = (str(row.status), row.reason, row.basis)  # (fork, Q336)
            await _commit_costar_decision(session, keep, row, CostarStatus.REVOKED, None, "撤回")
        await self._note_costar_decision(row, before)  # (fork, Q336)
        return True

    async def unrevoke_costar(self, record_id: int) -> bool:
        """撤销撤回: 记录转为 ``WITHDRAWN`` (``unrevoked``, 不删), 下次重刮按规则重新判定. 不是撤回状态的记录不动, 返回假."""
        async with self._write_session() as session, reviewing(session, "review_costar") as keep:  # (fork)
            await acquire_write_lock(session)
            row = await session.get(CostarRecord, record_id)
            if row is None or row.status is not CostarStatus.REVOKED:
                return False
            before = (str(row.status), row.reason, row.basis)  # (fork, Q336)
            # (fork) 不删: 留记录
            await _commit_costar_decision(session, keep, row, CostarStatus.WITHDRAWN, UNREVOKED, "撤销撤回")
        await self._note_costar_decision(row, before)  # (fork, Q336)
        return True

    async def get_actor_page_film_sites(self, actor_ids: Collection[int], number: str) -> dict[int, frozenset[str]]:
        """演员 id -> 演员资料站里页面作品列表 (``Actor.raw[站].film_numbers``) 列了这个番号、且该站身份核对已采用 (``actor_identity_records``
        的 ``accepted``) 的站名; 没有这样的站的演员不出现. 与 ``costar_identity_check`` 的 ``confirmed`` 同一口径, 只读."""
        ids = sorted({i for i in actor_ids if i is not None})
        folded = fold_number(number)
        if not ids or not folded:
            return {}
        accepted: dict[int, set[str]] = {}
        raws: dict[int, dict[str, Any]] = {}
        async with self._session() as session:
            for batch in chunks(ids):
                rows = await session.exec(
                    select(col(ActorIdentityRecord.actor_id), col(ActorIdentityRecord.site)).where(
                        col(ActorIdentityRecord.actor_id).in_(batch),
                        col(ActorIdentityRecord.status) == "accepted",
                        not_fill_only(),
                    )
                )
                for actor_id, site in rows.all():
                    accepted.setdefault(actor_id, set()).add(site)
                for actor in (await session.exec(select(Actor).where(col(Actor.id).in_(batch)))).all():
                    if actor.id is not None:
                        raws[actor.id] = actor.raw or {}
            stmt = select(col(Metadata.release), col(Metadata.title)).where(metadata_number_predicate(number))
            release, title = (await session.exec(stmt)).first() or (None, None)
        out: dict[int, frozenset[str]] = {}
        for actor_id, sites in accepted.items():
            listed = frozenset(
                site
                for site in sites
                if any(  # (fork, Q270) 条目日期和片名都对不上的是番号相同的另一部片
                    fold_number(n) == folded and not _other_entry(raws[actor_id].get(site), n, release, title)
                    for n in _listed(raws.get(actor_id, {}).get(site))
                )
            )
            if listed:
                out[actor_id] = listed
        return out

    async def get_film_official_actor_ids(self, number: str, names: Collection[str]) -> dict[str, int]:
        """(fork) 名字 -> 本片快照里官方给这个署名的女优编号 (``source_person_id``) 唯一对应的库内演员 (``actor_site_ids``).
        编号对不上任何演员、或对上几个的名字不出现."""
        wanted = set(names)
        async with self._session() as session:
            persons: dict[str, set[str]] = {}
            for raw in (await session.exec(select(Metadata.raw).where(metadata_number_predicate(number)))).all():
                for snap in (raw or {}).values():
                    for item in snap.get("actors") or [] if isinstance(snap, Mapping) else []:
                        if not (pid := item.get("source_person_id")):
                            continue
                        head, _ = split_actor_aliases(str(item.get("name") or ""))
                        for name in wanted & {str(item.get("name")), head}:
                            persons.setdefault(name, set()).add(str(pid))
            every = sorted({p for found in persons.values() for p in found})
            owners: dict[str, set[int]] = {}
            for batch in chunks(every):
                stmt = select(col(ActorSiteId.site_person_id), col(ActorSiteId.actor_id)).where(
                    col(ActorSiteId.site_person_id).in_(batch), col(ActorSiteId.site).in_(_DMM_ID_SITES)
                )
                for pid, actor_id in (await session.exec(stmt)).all():
                    owners.setdefault(pid, set()).add(actor_id)
        out: dict[str, int] = {}
        for name, pids in persons.items():
            found = {i for p in pids for i in owners.get(p, ())}
            if len(found) == 1:
                out[name] = next(iter(found))
        return out

    async def get_actor_known_names(self, actor_ids: Collection[int]) -> dict[int, tuple[str, ...]]:
        """(fork) 演员 id -> 展示名、别名与各资料页快照里的主名和别名."""
        out: dict[int, list[str]] = {}
        async with self._session() as session:
            for batch in chunks(sorted(actor_ids)):
                for actor in (await session.exec(select(Actor).where(col(Actor.id).in_(batch)))).all():
                    if actor.id is None:
                        continue
                    names = out.setdefault(actor.id, [])
                    names.append(actor.name)
                    for snap in (actor.raw or {}).values():
                        if isinstance(snap, Mapping):
                            names += [v for v in (snap.get("name"), *(snap.get("aliases") or [])) if isinstance(v, str)]
                for alias in (await session.exec(select(ActorAlias).where(col(ActorAlias.actor_id).in_(batch)))).all():
                    out.setdefault(alias.actor_id, []).append(alias.name)
        return {actor_id: tuple(dict.fromkeys(names)) for actor_id, names in out.items()}

    async def get_actor_birthdays(self, actor_ids: Collection[int]) -> dict[int, str]:
        """(fork) 演员 id -> 生日; 没有生日的不在结果里."""
        out: dict[int, str] = {}
        async with self._session() as session:
            for batch in chunks(sorted(set(actor_ids))):
                stmt = select(col(Actor.id), col(Actor.birthday)).where(col(Actor.id).in_(batch))
                out.update({int(i): day for i, day in (await session.exec(stmt)).all() if i is not None and day})
        return out

    async def get_identity_verified_actor_ids(self, actor_ids: Collection[int]) -> set[int]:
        """(fork) 这些演员里有身份核对已采用的资料页的."""
        found: set[int] = set()
        async with self._session() as session:
            for batch in chunks(sorted(actor_ids)):
                stmt = select(col(ActorIdentityRecord.actor_id)).where(
                    col(ActorIdentityRecord.actor_id).in_(batch), col(ActorIdentityRecord.status) == "accepted"
                )
                found.update((await session.exec(stmt)).all())
        return found

    async def page_added_costar_names(self, metadata_id: int) -> list[str]:
        """(fork) 这部片里只凭演员资料页补进名单的人 (规则收紧后重算撤下他们属于预期, 见 ``handlers/rule_rerun.py``)."""
        async with self._session() as session:
            stmt = select(col(CostarRecord.name)).where(col(CostarRecord.metadata_id) == metadata_id, page_listed())
            return list((await session.exec(stmt)).all())

    async def single_source_costar_names(self, metadata_id: int) -> list[str]:
        """(fork) 这部片里只有一个站点组列了、凭演员库资料或「没有冲突」补进名单的人 (两个独立完整演员表一致时重算撤下他们属于预期, 见 ``handlers/rule_rerun.py``)."""
        async with self._session() as session:
            stmt = select(CostarRecord).where(
                col(CostarRecord.metadata_id) == metadata_id,
                col(CostarRecord.status) == CostarStatus.ADOPTED,
                col(CostarRecord.reason).in_(
                    (
                        CostarReason.PROFILE_BACKED,
                        CostarReason.SINGLE_SOURCE_NO_CONFLICT,
                        CostarReason.TITLE_NAMED,
                        CostarReason.WIKI_LISTED,
                    )
                ),
            )
            return [row.name for row in (await session.exec(stmt)).all() if len(set(row.groups or [])) == 1]

    async def get_film_page_people(
        self, number: str, official_has: Callable[[str], Awaitable[bool]] | None = None
    ) -> list[FilmPageRow]:
        """(fork) 资料页 (身份核对已采用) 作品表里有本片的非男演员, 每行见 ``FilmPageRow``.

        页面写的番号要与本片完全一致. 只差开头数字的 (``XYZ-061`` 与 ``24XYZ-061`` 是两部片) 要发行日和片名也对得上才算, 页面没给
        发行日和片名就不算证据; 页面带数字段而本片不带、本片已采用的 MGStage 编号正好是它时算.
        """
        async with self._session() as session:
            listings = await actor_film_index(session).listings(session, number)
            stmt = select(col(Metadata.release), col(Metadata.title), col(Metadata.external_ids)).where(
                metadata_number_predicate(number)
            )
            film = (await session.exec(stmt)).first()
            release, title, external = film or (None, None, None)
            release = (release or "")[:10]
            mgstage = str((external or {}).get("mgstage") or "").rstrip("/").rsplit("/", 1)[-1]
            actors: dict[int, Actor] = {}
            for batch in chunks(sorted({actor_id for actor_id, _, _ in listings})):
                for actor in (await session.exec(select(Actor).where(col(Actor.id).in_(batch)))).all():
                    if actor.id is not None and actor.gender != ActorGender.MALE:
                        actors[actor.id] = actor
            found: dict[int, set[str]] = {}
            proven: set[int] = set()  # (fork) 资料页条目能确认就是本片的演员
            owners_same: dict[int, bool] = {}
            entries: dict[int, set[tuple[str, str]]] = {}
            dates: dict[int, set[tuple[str, str]]] = {}  # (fork) 列本片的那一条写的日期: 演员 -> (站, 日期)
            elsewhere: list[tuple[int, str, str, str]] = []  # (fork) 条目其实是另一部片的
            for actor_id, site, written in listings:
                if (actor := actors.get(actor_id)) is None:
                    continue
                entry = None
                if site in FILM_ENTRY_SITES:  # (fork) 番号相同的另一部片: 不当证据也不当反证
                    entry = (((actor.raw or {}).get(site) or {}).get("film_entries") or {}).get(written)
                    if same_entry(entry, release, title) and number_match(written, number) is not NumberMatch.NONE:
                        proven.add(actor_id)
                    if site in OTHER_FILM_SITES and other_film(entry, release, title):
                        if number_match(written, number) is not NumberMatch.NONE:
                            elsewhere.append((actor_id, site, written, str(entry)))
                        continue
                match = number_match(written, number)
                if match is NumberMatch.EXACT or (
                    match is NumberMatch.WITHOUT_LEADING_DIGITS
                    and (
                        (mgstage and number_match(written, mgstage) is NumberMatch.EXACT)
                        or _same_day_and_title((actor.raw or {}).get(site), release, title)
                    )
                ):
                    found.setdefault(actor_id, set()).add(site)
                    if day := str(entry or "").partition(" ")[0]:
                        dates.setdefault(actor_id, set()).add((site, day))
                    entries.setdefault(actor_id, set()).add((site, written))
            accepted: dict[int, dict[str, ActorIdentityRecord]] = {}
            for batch in chunks(sorted({*found, *(item[0] for item in elsewhere)})):
                stmt = select(ActorIdentityRecord).where(
                    col(ActorIdentityRecord.actor_id).in_(batch),
                    col(ActorIdentityRecord.status) == "accepted",
                    not_fill_only(),
                )
                for record in (await session.exec(stmt)).all():
                    accepted.setdefault(record.actor_id, {})[record.site] = record
            spellings = await _studio_spellings(session) if found else {}
            provider_kin = await _provider_kin(session, (actors[i] for i in sorted(found)))
            out: list[FilmPageRow] = []
            for actor_id in sorted(found):
                actor = actors[actor_id]
                records = accepted.get(actor_id, {})
                sites = found[actor_id] & records.keys()
                if not sites:
                    continue
                oldest = [
                    str(snap["films_oldest"])[:10]
                    for snap in (actor.raw or {}).values()
                    if isinstance(snap, Mapping) and snap.get("films_oldest")
                ]
                early = bool(release and oldest and release < min(oldest))
                aliases = await session.exec(select(ActorAlias.name).where(col(ActorAlias.actor_id) == actor_id))
                names = (actor.name, *aliases.all())
                added = await page_added_films(session, names)
                self_proving = {fold_number(n) for n in (number, *added.values())}
                confirmed = tuple(s for s in sorted(sites) if _page_confirmed(records[s], self_proving))
                dated = select(col(Metadata.id), col(Metadata.release)).join(
                    MetadataActor, col(MetadataActor.metadata_id) == col(Metadata.id)
                )
                dated = dated.where(
                    col(MetadataActor.actor_id) == actor_id, col(Metadata.number).collate("NOCASE") != number
                )
                others = [str(day) for film, day in (await session.exec(dated)).all() if day and film not in added]
                works = (
                    await session.exec(
                        select(col(Metadata.release), col(Metadata.studio))
                        .join(MetadataActor, col(MetadataActor.metadata_id) == col(Metadata.id))
                        .where(
                            col(MetadataActor.actor_id) == actor_id, col(Metadata.number).collate("NOCASE") != number
                        )
                    )
                ).all()
                released = sorted(str(day)[:10] for day, _ in works if day)
                studios = sorted(
                    {name for _, studio in works if studio for name in (studio, *spellings.get(studio, ()))}
                )
                costars = [
                    name
                    for site, written in sorted(entries[actor_id])
                    if site in sites
                    for name in stored_cast_names(
                        str(n) for n in (((actor.raw or {}).get(site) or {}).get("film_costars") or {}).get(written, [])
                    )
                ]
                gap = _era_gap(release, others)
                shared = tuple(dict.fromkeys(costars))
                born = actor.birthday or ""
                same = actor_id in proven or any(
                    _same_day_and_title((actor.raw or {}).get(s), release, title) for s in sites
                )
                owners_same[actor_id] = same
                unread = tuple(s for s in sorted(sites) if s in _REREAD_SITES and _unread(actor, s))
                out.append(
                    (
                        actor.name,
                        tuple(sorted(sites)),
                        names,
                        early,
                        "",
                        confirmed,
                        shared,
                        gap,
                        born,
                        same,
                        "",
                        unread,
                        number in added.values(),
                        tuple(sorted({day for site, day in dates.get(actor_id, ()) if site in sites})),
                        released[0] if released else "",
                        released[-1] if released else "",
                        tuple(studios),
                        await _kin(session, actor, names, provider_kin),
                        _own_page_names(actor.raw, sites),
                    )
                )
            # (fork) 素人百科页条目写的共演者: 只是线索, 多一个「谁的页面写的」
            for actor_id, site, written in sorted(listings):
                if (
                    site != "sougouwiki"
                    or site not in accepted.get(actor_id, {})
                    or site not in found.get(actor_id, set())
                ):
                    continue
                owner = actors[actor_id]
                mentioned = ((owner.raw or {}).get(site) or {}).get("film_costars") or {}
                if number_match(written, number) is NumberMatch.NONE:
                    continue
                out.extend(
                    (
                        name,
                        (),
                        (name,),
                        False,
                        owner.name,
                        (),
                        (),
                        0,
                        "",
                        owners_same.get(actor_id, False),
                        "",
                        (),
                        False,
                        (),
                        "",
                        "",
                        (),
                        (),
                        (),
                    )
                    for name in stored_cast_names(str(n) for n in mentioned.get(written, []))
                )
            # (fork) 另一部片条目里的人 (页面主人与同条目的出演者): 末项写明哪一条, 只给收尾裁定认「另一部片的人」, 不当候选
            for actor_id, site, written, entry in sorted(elsewhere):
                if site not in accepted.get(actor_id, {}):
                    continue
                owner = actors[actor_id]
                aliases = await session.exec(select(ActorAlias.name).where(col(ActorAlias.actor_id) == actor_id))
                where = f"{owner.name} 的 {site} 页 {written} 那一条是另一部片 ({entry.strip()})"
                people = [(owner.name, (owner.name, *aliases.all()))]
                listed = (((owner.raw or {}).get(site) or {}).get("film_costars") or {}).get(written, [])
                people += [(name, (name,)) for name in stored_cast_names(str(n) for n in listed)]
                out.extend(
                    (name, (), names, False, "", (), (), 0, "", False, where, (), False, (), "", "", (), (), ())
                    for name, names in people
                )
            return out

    async def costar_split_names(self, metadata_id: int) -> set[str]:
        """(fork) 这部片被拆分移出过的演员展示名 (拆分记录: 记录在案的反证)."""
        async with self._session() as session:
            return await split_away_names(session, metadata_id)

    async def costar_independent_listing(
        self, numbers: Collection[str], names: Collection[str], *, exclude_metadata_id: int | None = None
    ) -> tuple[str, ...]:
        """(fork, Q563) ``numbers`` 里库内有、且某个独立来源的原始名单 (不含旧 NFO 与参考 / 佐证站) 署着这些名字之一的番号."""
        keys = {match_key(n) for n in names} - {""}
        found: dict[str, None] = {}
        async with self._session() as session:
            for batch in chunks(list(numbers)):
                stmt = select(Metadata).where(col(Metadata.number).collate("NOCASE").in_(batch))
                for row in (await session.exec(stmt)).all():
                    if row.id == exclude_metadata_id:
                        continue
                    for source, snapshot in (row.raw or {}).items():
                        group = site_group(source)
                        if group == NFO_SOURCE or group in NOT_ENOUGH_ALONE_GROUPS or not isinstance(snapshot, dict):
                            continue
                        listed = (a.get("name") for a in snapshot.get("actors") or [] if isinstance(a, dict))
                        if any(match_key(n) in keys for n in listed if n):
                            found[row.number] = None
        return tuple(found)

    async def costar_identity_check(
        self, ids_by_name: Mapping[str, Collection[int]], number: str, *, exclude_metadata_id: int | None = None
    ) -> dict[str, tuple[str, frozenset[str]]]:
        """候选共演在演员库里的身份核对结果 (Q108 的 ``actor_identity_records`` 与演员页作品列表), 每个名字一项 (结果, 判 accepted 且作品列表里有本片的站):

        - ``confirmed``: 命中的演员有 ``accepted`` 的站点结果, 且那个站的作品列表里有这个番号; (fork) ``unchecked`` (性别未知放行、库里还没有
          她的片可对作品) 的站点结果, 作品列表里有这个番号也算: 演员页上列着本片本身就是这一部的作品证据 (用户 12-19 定「演员本人作品表里有这部片
          算另一个独立来源」), 只是这个人有 ``suspect`` / ``foreign`` 的站点结果时不算;
        - ``suspect``: 命中的演员有判定记录, 却没有一条是 ``accepted`` (都是 suspect / foreign / held 等);
        - ``profiled`` (fork): 命中且只命中一个演员实体, 他不是占位 (有资料项 / 头像 / 通过核对的站点结果 / 在库里至少 ``PROFILED_MIN_FILMS`` 部影片里出演), 也没有 suspect;
          单一来源列了他又没有冲突时可以补进名单 (``rescue.judge_costar``, 用户 12-18 #9). 「在库里出演」只数别的影片 (``exclude_metadata_id`` 是
          当前这部, 本片的名单正是被判断的对象) 且名单来自网上来源的 (旧 NFO 并进来的名单不是证据, 用户 12-15 / 12-19);
        - ``established`` (fork): 在 ``profiled`` 之上, 实体有资料项且在库里出演 (口径同上) 至少 ``ESTABLISHED_MIN_FILMS`` 部: 不受短名规则限制;
        - ``unknown``: 演员库里没有这个人 / 只有名字没有资料 / 有 accepted 且站点列了作品、但作品列表里没有这个番号 (反证, 不算 profiled).
        实体 id 由调用方给 (聚合已按名字查过一次, 这里不再查); 同名多人没有 id, 也是 ``unknown``, 由聚合另按 ``ambiguous`` 处理.
        """
        ids = sorted({i for found in ids_by_name.values() for i in found})
        folded = fold_number(number)
        records: dict[int, list[ActorIdentityRecord]] = {}
        raws: dict[int, dict[str, Any]] = {}
        profiled: set[int] = set()
        established: set[int] = set()
        with_profile: set[int] = set()
        independent: set[int] = set()  # (fork, Q563) 别的片的名单来自独立来源的
        async with self._session() as session:
            for batch in chunks(ids):
                for rec in (
                    await session.exec(select(ActorIdentityRecord).where(col(ActorIdentityRecord.actor_id).in_(batch)))
                ).all():
                    records.setdefault(rec.actor_id, []).append(rec)
                for actor in (await session.exec(select(Actor).where(col(Actor.id).in_(batch)))).all():
                    if actor.id is None:
                        continue
                    raws[actor.id] = actor.raw or {}
                    if actor_has_profile(actor):
                        profiled.add(actor.id)
                        with_profile.add(actor.id)
                films = select(col(MetadataActor.actor_id), col(Metadata.field_sources)).join(
                    Metadata, col(Metadata.id) == col(MetadataActor.metadata_id)
                )
                films = films.where(col(MetadataActor.actor_id).in_(batch))
                if exclude_metadata_id is not None:
                    films = films.where(col(MetadataActor.metadata_id) != exclude_metadata_id)
                counts: dict[int, int] = {}
                for actor_id, sources in (await session.exec(films)).all():
                    primary = str((sources or {}).get("actors", "")).split(",")[0].split(":", 1)[0]
                    if primary == NFO_SOURCE:
                        continue  # 名单是旧 NFO 并进来的: 不算网上来源列出的作品
                    if primary and primary not in NOT_ENOUGH_ALONE_GROUPS:  # (fork, Q563)
                        independent.add(actor_id)
                    counts[actor_id] = counts.get(actor_id, 0) + 1
                profiled.update(i for i, n in counts.items() if n >= PROFILED_MIN_FILMS)
                established.update(i for i, n in counts.items() if n >= ESTABLISHED_MIN_FILMS and i in with_profile)
        release, library_dates = await self._costar_release_context(number, exclude_metadata_id, ids, raws, records)
        margin = self.actor_rules().costar_oldest_margin_days  # (fork)
        out: dict[str, tuple[str, frozenset[str]]] = {}
        for name, found in ids_by_name.items():
            recs = [r for i in found for r in records.get(i, ())]
            accepted = [r for r in recs if r.status == "accepted"]
            sites = self._confirming_sites(recs, raws, folded, release, margin)
            contradicted = (
                bool(accepted)
                and not sites
                and self._film_missing_in_covered_period(  # 只填空页不作证, 也不当反证
                    [r for r in accepted if not (r.detail or {}).get(FILL_ONLY)], raws, release, library_dates
                )
            )
            if sites:
                verdict = "confirmed"
            elif recs and not accepted:
                verdict = "suspect"
            elif contradicted:
                verdict = "unknown"
            elif len(found) == 1 and (accepted or next(iter(found)) in profiled):
                verdict = "established" if next(iter(found)) in established else "profiled"
            else:
                verdict = "unknown"
            if verdict in ("established", "profiled") and next(iter(found)) in independent:  # (fork, Q563)
                sites = sites | {INDEPENDENT_WORKS}
            out[name] = (verdict, sites)
        if exclude_metadata_id is not None:  # (fork) 拆开的两位同片: 单一来源不硬归, 要两个独立来源
            halves = await self._split_counterparts_on(exclude_metadata_id)
            for name, found in ids_by_name.items():
                if halves & set(found):
                    out[name] = ("unknown", frozenset())
        return out

    @staticmethod
    def _confirming_sites(
        recs: Sequence[ActorIdentityRecord],
        raws: Mapping[int, dict[str, Any]],
        folded: str,
        release: str | None,
        margin: int,
    ) -> frozenset[str]:
        """作品表里列了本片的站 (``costar_identity_check`` 与 ``costar_coverage_gaps`` 共用)."""
        accepted = [r for r in recs if r.status == "accepted"]
        # (fork) 放行未核对的站也看作品列表; 这个人有被判不是他的站点结果时不看
        denied = any(r.status in _DENIED for r in recs)
        usable = accepted if denied else [r for r in recs if r.status in ("accepted", "unchecked")]
        usable = [r for r in usable if not (r.detail or {}).get(FILL_ONLY)]  # 只填空页的作品表不作证
        return frozenset(
            r.site
            for r in usable
            if folded in {fold_number(n) for n in _listed(raws.get(r.actor_id, {}).get(r.site))}
            and not _all_listed_later(r.site, raws.get(r.actor_id, {}).get(r.site), release, margin)
        )

    async def costar_coverage_gaps(
        self, ids_by_name: Mapping[str, Collection[int]], number: str, *, exclude_metadata_id: int | None = None
    ) -> dict[str, tuple[CoverageGap, ...]]:
        """(fork, Q336) ``costar_identity_check`` 判反证的那些缺口 (同一口径与同一批输入), 按名字; 只读. 没有反证的名字不出现."""
        ids = sorted({i for found in ids_by_name.values() for i in found})
        if not ids:
            return {}
        folded = fold_number(number)
        records: dict[int, list[ActorIdentityRecord]] = {}
        raws: dict[int, dict[str, Any]] = {}
        async with self._session() as session:
            for batch in chunks(ids):
                for rec in (
                    await session.exec(select(ActorIdentityRecord).where(col(ActorIdentityRecord.actor_id).in_(batch)))
                ).all():
                    records.setdefault(rec.actor_id, []).append(rec)
                for actor in (await session.exec(select(Actor).where(col(Actor.id).in_(batch)))).all():
                    if actor.id is not None:
                        raws[actor.id] = actor.raw or {}
        release, library_dates = await self._costar_release_context(number, exclude_metadata_id, ids, raws, records)
        margin = self.actor_rules().costar_oldest_margin_days
        out: dict[str, tuple[CoverageGap, ...]] = {}
        for name, found in ids_by_name.items():
            recs = [r for i in found for r in records.get(i, ())]
            if self._confirming_sites(recs, raws, folded, release, margin):
                continue
            accepted = [r for r in recs if r.status == "accepted" and not (r.detail or {}).get(FILL_ONLY)]
            if gaps := self._coverage_gaps(accepted, raws, release, library_dates, number=number):
                out[name] = tuple(gaps)
        return out

    async def _split_counterparts_on(self, metadata_id: int) -> set[int]:
        """这部片挂着拆分 (没撤销) 的某一位时, 另一位的 id."""
        async with self._session() as session:
            linked = set(
                (
                    await session.exec(
                        select(MetadataActor.actor_id).where(col(MetadataActor.metadata_id) == metadata_id)
                    )
                ).all()
            )
            rows = (
                await session.exec(
                    select(ActorCorrection.actor_id, ActorCorrection.new_value).where(
                        col(ActorCorrection.kind) == "split", col(ActorCorrection.reverted_at).is_(None)
                    )
                )
            ).all()
        out: set[int] = set()
        for old, new_value in rows:
            new = new_value.get("actor_id") if isinstance(new_value, dict) else None
            if isinstance(new, int):
                out |= {new} if old in linked else set()
                out |= {old} if new in linked else set()
        return out

    async def _costar_release_context(
        self,
        number: str,
        exclude_metadata_id: int | None,
        ids: Sequence[int],
        raws: Mapping[int, dict[str, Any]],
        records: Mapping[int, Sequence[ActorIdentityRecord]],
    ) -> tuple[str | None, dict[tuple[int, str], list[str]]]:
        """本片的发行日 (``YYYY-MM-DD``, 没有则 ``None``), 与被接受的资料站作品表里「库里能对上的作品」的发行日 (按 (演员, 站) 分), 供反证的覆盖期判断."""
        library: dict[tuple[int, str], list[str]] = {}
        async with self._session() as session:
            if exclude_metadata_id is not None:
                row = (await session.exec(select(Metadata.release).where(Metadata.id == exclude_metadata_id))).first()
            else:
                row = (await session.exec(select(Metadata.release).where(metadata_number_predicate(number)))).first()
            release = str(row)[:10] if row else None
            if release is None:
                return None, library
            by_fold: dict[str, list[str]] | None = None
            for actor_id in ids:
                for rec in records.get(actor_id, ()):
                    if rec.status != "accepted":
                        continue
                    folded = {fold_number(n) for n in _listed(raws.get(actor_id, {}).get(rec.site))}
                    if by_fold is None:
                        by_fold = await library_numbers(session)
                    stored = list(dict.fromkeys(n for key in folded for n in by_fold.get(key, ())))
                    dates: list[str] = []
                    seen: set[int] = set()  # (fork) 只差大小写的几种写法可能分在两批里
                    for batch in chunks(stored):
                        found = await session.exec(
                            select(Metadata.id, Metadata.release).where(
                                col(Metadata.number).collate("NOCASE").in_(batch)
                            )
                        )
                        for film_id, day in found.all():
                            if day and film_id is not None and film_id not in seen:
                                seen.add(film_id)
                                dates.append(str(day)[:10])
                    library[(actor_id, rec.site)] = dates
        return release, library

    @staticmethod
    def _film_missing_in_covered_period(
        accepted: Sequence[ActorIdentityRecord],
        raws: Mapping[int, dict[str, Any]],
        release: str | None,
        library_dates: Mapping[tuple[int, str], Sequence[str]],
    ) -> bool:
        """被接受的资料站列了作品却没有本片, 即反证 (判定与缺口明细见 ``_coverage_gaps``)."""
        return bool(CostarsRepoMixin._coverage_gaps(accepted, raws, release, library_dates))

    @staticmethod
    def _coverage_gaps(
        accepted: Sequence[ActorIdentityRecord],
        raws: Mapping[int, dict[str, Any]],
        release: str | None,
        library_dates: Mapping[tuple[int, str], Sequence[str]],
        *,
        number: str | None = None,
    ) -> list[CoverageGap]:
        """被接受的资料站列了作品却没有本片, 且至少一个这样的站的作品表覆盖本片发行日所在的时期: 反证.

        只认作品表按时间连续的站 (``TIME_ORDERED_FILM_SITES``: 分页从新到旧; 或站点自己声明列全, ``films_complete``). 编辑手录的站
        (``HAND_EDITED_FILM_SITES``) 条目不全、也不随新片更新, 缺一部不说明什么, 不参与.
        覆盖期: 下限取站点给的 ``films_oldest`` 与库里能对上的作品里最早的; 上限取 min(快照取回日 (旧快照没有就用判定日), 库里能对上的作品里最晚的发行日):
        快照之后才发行的片, 表里本来就不会有. 本片没有发行日、作品表没有任何日期时不判反证.
        """
        gaps: list[CoverageGap] = []
        if not release:
            return gaps
        for rec in accepted:
            snap = raws.get(rec.actor_id, {}).get(rec.site) or {}
            if not snap.get("film_numbers"):
                continue
            if rec.site in HAND_EDITED_FILM_SITES or (
                rec.site not in TIME_ORDERED_FILM_SITES and not snap.get("films_complete")
            ):
                continue
            dates = [d for d in library_dates.get((rec.actor_id, rec.site), ()) if d]
            oldest = snap.get("films_oldest")
            lows = [d for d in (oldest, *dates) if d]
            if not lows:
                continue
            low = min(lows)
            fetched = (
                snap.get("fetched_at") or rec.snapshot_fetched_at or rec.assessed_at.isoformat()
            )  # 旧快照没记取回日时用判定日
            latest = max(dates) if dates else None
            highs = [str(d)[:10] for d in (fetched, latest) if d]
            if highs and low <= release <= min(highs):  # 没有任何上限依据时不判: 不知道快照覆盖到哪天
                if latest and str(latest)[:10] < str(fetched)[:10]:
                    high_basis = HighBasis.LIBRARY_LATEST
                elif snap.get("fetched_at"):
                    high_basis = HighBasis.CONTENT_FETCHED_AT
                elif rec.snapshot_fetched_at:
                    high_basis = HighBasis.RECORD_SNAPSHOT_FETCHED_AT
                else:
                    high_basis = HighBasis.ASSESSED_AT
                url = snap.get("source_url")
                provider_ids = snap.get("provider_ids")
                person_id = provider_ids.get(rec.site) if isinstance(provider_ids, Mapping) else None
                listed = _listed(snap)
                gaps.append(
                    CoverageGap(
                        site=rec.site,
                        actor_id=rec.actor_id,
                        person_id=str(person_id) if person_id else None,
                        url=str(url) if url else None,
                        low=str(low),
                        low_basis=LowBasis.FILMS_OLDEST if oldest and low == oldest else LowBasis.LIBRARY_OLDEST,
                        high=min(highs),
                        high_basis=high_basis,
                        release=release,
                        listed_count=len(listed),
                        neighbors=_neighbors(listed, number),
                    )
                )
        return gaps
