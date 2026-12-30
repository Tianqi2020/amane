"""孤儿分类实体: 没有任何影片引用、且不在保留之列 (用户动过; (fork) 资料齐全或还没刮完的演员) 的标签 / 演员 / 导演 / 制作商 / 发行商 / 系列.

维护接口 (``api/routes/maintenance.py``) 按整类查找与删除; 影片写入后 ``prune_dropped_facets`` 只看这部片刚换掉的名字
(重刮把系列名从打码写法换成完整写法等, 旧实体随之没了影片), 两处共用同一套判定, 删除都在写事务内判定.
(fork) 删除一律经 ``_delete_recorded`` 记进撤销记录.
用户标签 (``UserTag``) 是用户自建的, 不在范围内.
"""

from collections.abc import Callable, Collection, Iterable, Mapping
from dataclasses import dataclass, field
from typing import Any, Final

import structlog
from sqlalchemy import ColumnElement, and_, exists, func, literal, or_, select, text
from sqlalchemy import delete as sqla_delete
from sqlmodel import col
from sqlmodel import select as sm_select
from sqlmodel.ext.asyncio.session import AsyncSession

from ...aggregate.actor_dup import is_short_kana  # (fork)
from ...aggregate.stale import is_failure_reason, retry_decision, stale_reason  # (fork)
from ...enums import ActorField, ActorGender  # (fork)
from ...media.placeholders import is_placeholder_url  # (fork)
from ...performer_flag.kinds import FlagLevel  # (fork)
from ...undo import BATCH_SIZE, Staged, new_batch, staged  # (fork)
from ...undo.finish import ORPHAN_KIND, RESTORED_MARK  # (fork)
from ...utils.name_key import match_key  # (fork)
from ..actor_page_index import note_actor_rows  # (fork)
from ..actor_trust_models import ActorTrustedSite  # (fork)
from ..models import (
    Actor,
    ActorAlias,
    ActorCorrection,
    ActorSiteRetry,
    ActorUserTag,
    CostarRecord,
    CostarStatus,
    Director,
    FacetDedupReview,
    FacetDedupStatus,
    FacetKind,
    FacetRule,
    FacetRuleChange,
    FacetRuleOrigin,
    Metadata,
    MetadataActor,
    MetadataDirector,
    MetadataTag,
    Publisher,
    Series,
    SeriesCatalogLink,
    Studio,
    Tag,
    Task,
    TaskStatus,
    TaskType,
)
from ..performer_flag_models import ActorPerformerFlag  # (fork)
from ..removal_log import record_actor
from ..repo_types import _utcnow  # (fork)
from .actor_protections import MANUAL_ID_KIND  # (fork)
from .base import RepositoryMixinBase, acquire_write_lock, chunks, no_index

logger = structlog.get_logger()

ORPHAN_KINDS: Final[tuple[FacetKind, ...]] = (
    FacetKind.TAG,
    FacetKind.ACTOR,
    FacetKind.DIRECTOR,
    FacetKind.STUDIO,
    FacetKind.PUBLISHER,
    FacetKind.SERIES,
)

type _Entity = Actor | Director | Tag | Studio | Publisher | Series

_ENTITY: Final[dict[FacetKind, type[_Entity]]] = {
    FacetKind.ACTOR: Actor,
    FacetKind.DIRECTOR: Director,
    FacetKind.TAG: Tag,
    FacetKind.STUDIO: Studio,
    FacetKind.PUBLISHER: Publisher,
    FacetKind.SERIES: Series,
}

# 关联表: 有行即被引用.
_LINK: Final[dict[FacetKind, tuple[Any, Any]]] = {
    FacetKind.ACTOR: (MetadataActor, MetadataActor.actor_id),
    FacetKind.DIRECTOR: (MetadataDirector, MetadataDirector.director_id),
    FacetKind.TAG: (MetadataTag, MetadataTag.tag_id),
}
# 影片真值列里的名字: 列表列 (JSON) 与标量列.
_LIST_COLUMN: Final[dict[FacetKind, str]] = {
    FacetKind.ACTOR: "actors",
    FacetKind.DIRECTOR: "directors",
    FacetKind.TAG: "tags",
}
_SCALAR_COLUMN: Final[dict[FacetKind, Any]] = {
    FacetKind.STUDIO: Metadata.studio,
    FacetKind.PUBLISHER: Metadata.publisher,
    FacetKind.SERIES: Metadata.series,
}


@dataclass(frozen=True, slots=True)
class RetrySites:
    """(fork) 现在还会重试演员请求的站 (``handlers/actor_retry.py::retrying_sites``): 带失败标记的快照看两类, 从没取到过的只排资料站."""

    profile: frozenset[str] = frozenset()
    images: frozenset[str] = frozenset()


PROTECT_FAVORITE: Final = "favorite"
PROTECT_FACET_RULE: Final = "facet_rule"
PROTECT_DEDUP_REVIEW: Final = "facet_dedup_review"
PROTECT_USER_TAG: Final = "user_tag"
PROTECT_LOCKED: Final = "locked_fields"
PROTECT_ALIASES: Final = "aliases"
PROTECT_PUSHED: Final = "actor_push"
PROTECT_PERSON: Final = "person_data"
PROTECT_CATALOG: Final = "series_catalog"
PROTECT_PERFORMER_FLAG: Final = "performer_flag"  # (fork) 变性 / 伪娘类标记的演员: 影片标记用, 不当空条目清掉
PROTECT_TRUSTED_SITE: Final = "trusted_site"  # (fork) 用户在演员页认定过某站可信 (``ActorTrustedSite``)
PROTECT_PENDING_COSTAR: Final = "pending_costar"  # (fork) 名字 (或别名) 在待审共演里: 采纳了就会回到影片上
PROTECT_MANUAL_ID: Final = "manual_id"  # (fork) 用户手填过外部编号
PROTECT_RESTORED: Final = "restored"  # (fork) 用户从清理留档里放回的条目, 不再当空条目清
# (fork) 没有影片但资料齐全且刮完的非男演员 (``_has_complete_profile``)
PROTECT_COMPLETE_PROFILE: Final = "complete_profile"
PROTECT_SCRAPE_PENDING: Final = "scrape_pending"  # (fork) 还有排队 / 运行中的演员刮削: 没刮完, 这次不判
UNJUDGED_REVIEW_STATUSES: Final = (FacetDedupStatus.PENDING, FacetDedupStatus.WITHDRAWN)
"""(fork) 查重自动生成、还没人判过的待审与撤回的记录: 不算用户动过, 不挡空条目清理 (清理时把指向它的待审一起撤回, ``_withdraw_pending_reviews``)."""


class OrphanCleanupBusy(Exception):
    """删除时队列里有排队或运行中的任务."""


@dataclass(frozen=True, slots=True)
class OrphanEntity:
    id: int
    name: str


@dataclass(slots=True)
class OrphanKindScan:
    """一类实体的扫描结果: ``items`` 是可删的孤儿; ``protected`` 是没有影片引用但保留的 (用户动过; (fork) 演员还有资料齐全、还没刮完), 按原因计数 (一个实体可有多个原因)."""

    kind: FacetKind
    items: list[OrphanEntity] = field(default_factory=list)
    unreferenced: int = 0
    protected: dict[str, int] = field(default_factory=dict)


def _json_nonempty(column: Any) -> ColumnElement[bool]:
    """JSON 列是非空对象 / 数组 (在 SQL 里判, 不把整列读回来)."""
    items = func.json_each(column).table_valued("value")
    return and_(func.json_type(column).in_(("object", "array")), exists(select(literal(1)).select_from(items)))


def _json_has_key_besides(column: Any, key: str) -> ColumnElement[bool]:
    """(fork) JSON 对象列有 ``key`` 之外的键."""
    items = func.json_each(column).table_valued("key")
    return and_(
        func.json_type(column) == "object", exists(select(literal(1)).select_from(items).where(items.c.key != key))
    )


async def _display_holders(conn: Any, names: Collection[str]) -> dict[str, set[int]]:
    """(fork) 名字 -> 以它为展示名的演员 id."""
    held: dict[str, set[int]] = {}
    for chunk in chunks(sorted(names)):
        for actor_id, name in (
            await conn.execute(select(col(Actor.id), col(Actor.name)).where(col(Actor.name).in_(chunk)))
        ).all():
            held.setdefault(name, set()).add(actor_id)
    return held


async def _referenced_names(
    session: AsyncSession, kinds: Iterable[FacetKind], only: Mapping[FacetKind, Collection[str]] | None = None
) -> dict[FacetKind, set[str]]:
    """影片真值列里出现的名字, 每种一次 ``DISTINCT`` 查询 (列表列用 ``json_each``, 列名取自固定表).

    ``only`` 给出时只查这些名字 (影片写入后的局部清理: 不把整列的名字读回来)."""
    conn = await session.connection()
    names: dict[FacetKind, set[str]] = {}
    for kind in kinds:
        wanted = None if only is None else sorted(set(only.get(kind, ())))
        if wanted is not None and not wanted:
            names[kind] = set()
            continue
        rows: list[Any] = []
        if kind in _LIST_COLUMN:
            sql = f"SELECT DISTINCT j.value FROM metadata AS m, json_each(m.{_LIST_COLUMN[kind]}) AS j"
            if wanted is None:
                rows = list((await conn.execute(text(sql))).scalars().all())
            else:
                for chunk in chunks(wanted):
                    marks = ", ".join(f":n{i}" for i in range(len(chunk)))
                    params = {f"n{i}": name for i, name in enumerate(chunk)}
                    rows += (await conn.execute(text(f"{sql} WHERE j.value IN ({marks})"), params)).scalars().all()
        else:
            column = _SCALAR_COLUMN[kind]
            stmt = select(column).where(column.is_not(None)).distinct()
            if wanted is None:
                rows = list((await conn.execute(stmt)).scalars().all())
            else:
                for chunk in chunks(wanted):
                    rows += (await conn.execute(stmt.where(column.in_(chunk)))).scalars().all()
        names[kind] = {name for name in rows if isinstance(name, str) and name}
    return names


# (fork) 用户自己判过的查重记录; 待审、自动合并与重审撤回是程序做的.
_USER_REVIEW_STATUSES: Final = frozenset(
    {FacetDedupStatus.MERGED, FacetDedupStatus.REJECTED, FacetDedupStatus.UNDONE, FacetDedupStatus.RENAMED}
)


async def _rule_and_review_names(
    session: AsyncSession, kinds: Collection[FacetKind]
) -> tuple[dict[FacetKind, set[str]], dict[FacetKind, set[str]], dict[FacetKind, set[str]]]:
    """分类规则 (别名 / 屏蔽, 不含 r18dev 自动生成的; 12-21 审计 P4) 与重名查重记录里出现过的名字, 按种类. (fork) 查重记录只算判过 / 执行过的 (``UNJUDGED_REVIEW_STATUSES`` 不算);
    第三项只算用户判过的 (``_USER_REVIEW_STATUSES``)."""
    conn = await session.connection()
    rule_names: dict[FacetKind, set[str]] = {}
    for kind, source, target in (
        await conn.execute(
            select(col(FacetRule.kind), col(FacetRule.source_name), col(FacetRule.target_name)).where(
                col(FacetRule.origin)
                != FacetRuleOrigin.R18DEV  # (fork) 自动生成的规则不是「用户动过」, 不保护没有影片的实体
            )
        )
    ).all():
        if kind in kinds:
            bucket = rule_names.setdefault(kind, set())
            bucket.add(source)
            if target:
                bucket.add(target)
    review_names: dict[FacetKind, set[str]] = {}
    user_review_names: dict[FacetKind, set[str]] = {}  # (fork)
    for kind, names, suggested, decided, status in (
        await conn.execute(
            select(
                col(FacetDedupReview.kind),
                col(FacetDedupReview.names),
                col(FacetDedupReview.suggested_canonical),
                col(FacetDedupReview.decided_canonical),
                col(FacetDedupReview.status),
            ).where(col(FacetDedupReview.status).not_in(UNJUDGED_REVIEW_STATUSES))  # (fork)
        )
    ).all():
        if kind in kinds:
            row_names = {n for n in names or [] if isinstance(n, str)} | {n for n in (suggested, decided) if n}
            review_names.setdefault(kind, set()).update(row_names)
            if status in _USER_REVIEW_STATUSES:
                user_review_names.setdefault(kind, set()).update(row_names)
    return rule_names, review_names, user_review_names


async def _pushed_actor_ids(session: AsyncSession) -> set[int]:
    """演员推送任务载荷里明确列出的演员 id (推送全部演员的不算单个演员被动过)."""
    ids: set[int] = set()
    conn = await session.connection()
    for payload in (
        await conn.execute(select(col(Task.payload)).where(col(Task.type) == TaskType.ACTOR_PUSH))
    ).scalars():
        raw = (payload or {}).get("actor_ids")
        if isinstance(raw, list):
            ids.update(i for i in raw if isinstance(i, int))
    return ids


async def _pending_costar_keys(session: AsyncSession) -> set[str]:
    """(fork) 待审共演 (``CostarRecord`` 状态 ``PENDING``) 里出现的名字的比对键 (记录名与各来源写法)."""
    conn = await session.connection()
    keys: set[str] = set()
    for name, written in (
        await conn.execute(
            select(col(CostarRecord.name), col(CostarRecord.written)).where(
                col(CostarRecord.status) == CostarStatus.PENDING
            )
        )
    ).all():
        values = [name, *(written.values() if isinstance(written, dict) else ())]
        keys.update(key for key in (match_key(v) for v in values if isinstance(v, str) and v) if key)
    return keys


_PER_ENTRY_LIMIT: Final = 50
"""(fork) 一次清掉不超过这么多条时一条一记 (可单独放回), 再多按每 200 条一记 (同一批次号, 整批放回)."""

_KIND_LABEL: Final[dict[FacetKind, str]] = {
    FacetKind.TAG: "标签",
    FacetKind.ACTOR: "演员",
    FacetKind.DIRECTOR: "导演",
    FacetKind.STUDIO: "片商",
    FacetKind.PUBLISHER: "发行商",
    FacetKind.SERIES: "系列",
}


type _PendingReviews = dict[str, list[FacetDedupReview]]
"""(fork) 名字 -> 提到它的待审查重记录."""


async def _pending_reviews(session: AsyncSession, kind: FacetKind) -> _PendingReviews:
    """(fork) 这一类的待审查重记录, 按名字建索引 (一类读一次)."""
    stmt = sm_select(FacetDedupReview).where(
        col(FacetDedupReview.kind) == kind, col(FacetDedupReview.status) == FacetDedupStatus.PENDING
    )
    index: _PendingReviews = {}
    for row in (await session.exec(stmt)).all():
        for name in set(row.names or []):
            index.setdefault(name, []).append(row)
    return index


def _reviews_naming(index: _PendingReviews, names: Collection[str]) -> list[FacetDedupReview]:
    """(fork) 索引里提到这些名字、还没撤回的待审记录."""
    found = {row.id: row for name in names for row in index.get(name, ())}
    return [row for _, row in sorted(found.items()) if row.status is FacetDedupStatus.PENDING]


async def _delete_recorded(
    session: AsyncSession,
    scans: list[OrphanKindScan],
    records: Staged,
    origin: str,
    *,
    withdraw_reviews: bool = True,
    action: str = "delete_orphans",
    context: str = "清掉",
    payload: Mapping[str, Any] | None = None,
) -> None:
    """(fork) 删之前记进撤销记录 (留档写不进抛 ``UndoWriteError``); 不提交.

    ``withdraw_reviews`` 为假时不动待审查重记录. ``context`` 是记录标题的开头 (哪部片、哪一步清的)."""
    total = sum(len(scan.items) for scan in scans)
    size = 1 if total <= _PER_ENTRY_LIMIT else BATCH_SIZE
    batch = new_batch() if total > 1 else None
    for scan in scans:
        if not scan.items:
            continue
        model = _ENTITY[scan.kind]
        table = str(model.__tablename__)
        pending = await _pending_reviews(session, scan.kind) if withdraw_reviews else {}
        for start in range(0, len(scan.items), size):
            part = scan.items[start : start + size]
            names = [item.name for item in part]
            label = _KIND_LABEL[scan.kind]
            title = (
                f"{context}空条目: {label} {names[0]}"
                if len(part) == 1
                else f"{context}空{label} {len(part)} 条 ({'、'.join(names[:3])} 等)"
            )
            rec = records.new(
                kind=ORPHAN_KIND,
                title=title,
                action=action,
                origin=origin,
                entity=table,
                entity_id=part[0].id if len(part) == 1 else None,
                batch=batch,
            )
            rec.payload.update(payload or {})
            await rec.capture(table, [item.id for item in part])
            if reviews := [row.id for row in _reviews_naming(pending, names) if row.id]:
                await rec.capture("facet_dedup_reviews", reviews)
            await _delete_scanned(session, [OrphanKindScan(kind=scan.kind, items=part)], pending)
            await rec.stage()


async def prune_recorded(
    session: AsyncSession,
    scans: list[OrphanKindScan],
    records: Staged,
    *,
    context: str,
    number: str | None = None,
    withdraw_reviews: bool = True,
) -> bool:
    """(fork) 程序顺手清空条目 (写片、共演处置、名字同步、标签改回): 记进撤销记录, 提交成功后逐条打日志; 不提交.

    ``context`` 是记录标题的开头; ``number`` 是引起清理的番号, 整批改动没有单一番号时为 None.
    清理放在保存点里: 留档写不进时退回保存点、这次不清, 返回 False, 调用方的主写入照常提交.
    不要在外层保存点里调用: 外层保存点回滚时, 这里登记的记录和提交后日志收不回.
    ``origin`` 传默认值, 落库时换成当前操作者或 ``task:<任务号>`` (``db/operator_stamp``)."""
    from ...observability import get_task_id  # 延迟导入: 同 ``db/raw_archive``, 避免导入环

    assert not session.in_nested_transaction(), "prune_recorded 不能在保存点里调用"
    removed = [(str(scan.kind), item.id, item.name) for scan in scans for item in scan.items]
    if not removed:
        return True
    mark = records.mark()
    try:
        async with session.begin_nested():
            await _delete_recorded(
                session,
                scans,
                records,
                "user",
                withdraw_reviews=withdraw_reviews,
                action="prune_orphans",
                context=context,
                payload={"number": number},
            )
    except OSError:
        records.discard_since(mark)
        logger.warning(
            "empty entry cleanup skipped, undo archive not written",
            names=[name for _, _, name in removed],
            number=number,
            exc_info=True,
        )
        return False
    task_id = get_task_id()

    def log_removed() -> None:
        for kind, entity_id, name in removed:
            logger.info(
                "empty entry removed", kind=kind, entity_id=entity_id, name=name, number=number, task_id=task_id
            )

    records.on_commit(log_removed)
    return True


async def _actors_being_scraped(session: AsyncSession) -> set[int]:
    """(fork) 有排队或运行中的 ``ACTOR_SCRAPE`` 任务 (含被扣住的) 的演员 id (只认 JSON 整数的 ``actor_id``).

    不复用 ``ActorRetryRepoMixin.active_actor_scrape_ids``: 那里为了让站点重试不被成批任务挡住, 排队中的离线重算不计;
    这里决定删不删, 离线重算也会改这位演员的资料, 算「还没刮完」."""
    path = "$.actor_id"
    conn = await session.connection()
    stmt = select(func.json_extract(col(Task.payload), path)).where(
        no_index(col(Task.type)) == TaskType.ACTOR_SCRAPE,  # 走状态索引, 不读这一类的全部历史行
        col(Task.status).in_([TaskStatus.QUEUED, TaskStatus.RUNNING]),
        func.json_type(col(Task.payload), path) == "integer",
    )
    return {int(v) for v in (await conn.execute(stmt)).scalars() if v is not None}


async def _retry_counts(session: AsyncSession) -> dict[int, dict[str, int]]:
    """(fork) 演员 id -> 站 -> 已排过的站点重试次数 (``actor_site_retries``)."""
    conn = await session.connection()
    counts: dict[int, dict[str, int]] = {}
    for actor_id, site, retries in (
        await conn.execute(select(col(ActorSiteRetry.actor_id), col(ActorSiteRetry.site), col(ActorSiteRetry.retries)))
    ).all():
        counts.setdefault(actor_id, {})[site] = retries
    return counts


def _awaiting_retry(raw: Mapping[str, Any], retries: Mapping[str, int], sites: RetrySites | None) -> bool:
    """(fork) 还有站点请求失败、等着重试 (次数没用完): 快照带请求失败类 ``_stale`` (含还没排第一次的),
    或从没取到过的站记着重试行. 判定同 ``handlers/actor_retry.py::schedule_actor_retries``: 只算会排重试的站
    (``sites``; 自动刮削关着、站已从来源列表移除的不算, 站只是临时发不出请求的照算; None 为不按站筛), 身份存疑要重新取的快照它也不排."""
    # 函数内导入: handlers 依赖本层, 模块级导入成环.
    from ...handlers.actor_first_fetch import NOT_REQUEST_PROBLEMS
    from ...handlers.actor_retry import MAX_RETRIES

    stale_sites = None if sites is None else sites.profile | sites.images
    for site, snapshot in raw.items():
        reason = stale_reason(snapshot)
        if (
            reason is not None
            and is_failure_reason(reason)
            and reason not in NOT_REQUEST_PROBLEMS
            and retries.get(site, 0) < MAX_RETRIES
            and (stale_sites is None or site in stale_sites)
            and retry_decision(snapshot) not in ("refetch", "skip")
        ):
            return True
    return any(
        count < MAX_RETRIES and site not in raw and (sites is None or site in sites.profile)
        for site, count in retries.items()
    )


def has_complete_profile(*, scraped_at: object, image_urls: Iterable[object] | None, traits: Iterable[object]) -> bool:
    """(fork, 用户 12-27) 资料齐全且刮完: 有不是占位图的头像, 有生日或身材 (身高 / 三围 / 罩杯) 至少一项, 做过一次刮削.
    性别、简介单独不算. ``traits`` = 生日与身材各项."""
    return (
        scraped_at is not None
        and any(isinstance(url, str) and url and not is_placeholder_url(url) for url in image_urls or ())
        and any(traits)
    )


def _has_complete_profile(row: Any) -> bool:
    return has_complete_profile(
        scraped_at=row.scraped_at,
        image_urls=row.image_urls,
        traits=(row.birthday, row.height, row.bust, row.waist, row.hip, row.cup),
    )


def _bump(scan: OrphanKindScan, reason: str) -> None:
    scan.protected[reason] = scan.protected.get(reason, 0) + 1


def _candidate_query(kind: FacetKind) -> Any:
    """没有关联表行的实体, 只取需要的列; 用户动过的标记在 SQL 里算成布尔列."""
    model: Any = _ENTITY[kind]
    columns: list[Any] = [model.id.label("id"), model.name.label("name")]
    if kind is not FacetKind.ACTOR:
        columns.append(model.is_favorite.label("favorite"))
    else:
        columns += [
            col(Actor.match_key).label("match_key"),  # (fork) 比对待审共演的名字
            _json_nonempty(Actor.locked_fields).label("locked"),
            or_(
                _json_nonempty(Actor.raw),
                # (fork) 只记了性别来源 (多是影片名单推断的 film_cast) 不算人物资料: 资料站证实的性别同时会有 raw / provider_ids
                _json_has_key_besides(Actor.field_sources, str(ActorField.GENDER)),
                _json_nonempty(Actor.provider_ids),
                _json_nonempty(Actor.image_urls),
            ).label("person"),
            exists(select(literal(1)).where(col(ActorUserTag.actor_id) == col(Actor.id))).label("user_tagged"),
            exists(select(literal(1)).where(col(ActorAlias.actor_id) == col(Actor.id))).label("has_alias"),
            exists(  # (fork)
                select(literal(1)).where(
                    col(ActorCorrection.actor_id) == col(Actor.id), col(ActorCorrection.kind) == MANUAL_ID_KIND
                )
            ).label("manual_id"),
            exists(select(literal(1)).where(col(ActorPerformerFlag.actor_id) == col(Actor.id))).label("flagged"),
            exists(  # (fork) 不只是撞名 (``name_only``) 的标记
                select(literal(1)).where(
                    col(ActorPerformerFlag.actor_id) == col(Actor.id),
                    col(ActorPerformerFlag.level) != FlagLevel.NAME_ONLY,
                )
            ).label("flag_backed"),
            exists(select(literal(1)).where(col(ActorTrustedSite.actor_id) == col(Actor.id))).label(
                "trusted"
            ),  # (fork)
            (col(Actor.gender) == ActorGender.MALE).label("male"),
            col(Actor.image_urls).label("image_urls"),  # (fork) 以下: 资料齐全的判定
            col(Actor.birthday).label("birthday"),
            col(Actor.height).label("height"),
            col(Actor.bust).label("bust"),
            col(Actor.waist).label("waist"),
            col(Actor.hip).label("hip"),
            col(Actor.cup).label("cup"),
            col(Actor.last_scraped_at).label("scraped_at"),
            col(Actor.raw).label("raw"),
        ]
    if kind is FacetKind.SERIES:
        columns.append(
            exists(
                select(literal(1)).where(
                    col(SeriesCatalogLink.series_id) == col(Series.id), col(SeriesCatalogLink.catalog_id).is_not(None)
                )
            ).label("cataloged")
        )
    stmt = select(*columns)
    if kind in _LINK:
        link, fk = _LINK[kind]
        stmt = stmt.where(~exists(select(literal(1)).select_from(link).where(fk == model.id)))
    return stmt.order_by(model.id)


async def scan_orphans(
    session: AsyncSession,
    kinds: Iterable[FacetKind],
    only: Mapping[FacetKind, Collection[str]] | None = None,
    *,
    keep_scraped_actors: bool = False,
    retry_sites: RetrySites | None = None,
) -> list[OrphanKindScan]:
    """按 ``ORPHAN_KINDS`` 顺序返回所请求种类的扫描结果. ``only`` 给出时只判定这些名字的实体 (其余种类照常按 ``kinds``).
    (fork) ``keep_scraped_actors``: 刮削写入的人物资料、别名行、只撞名的标记仍保护演员 (影片写入时的局部清理用: 那里不先备份).

    「被影片引用」= 关联表有行 (SQL ``NOT EXISTS``), 或名字出现在任一影片的真值列里 (演员的别名也算, (fork) 别名是另一位演员的展示名时不算: 影片挂的是那一位); 二者有一即保留.
    「用户动过」(任一成立即保留, 拿不准一律算动过):
    - 收藏 (``is_favorite``): 导演 / 标签 / 制作商 / 发行商 / 系列;
    - 出现在分类规则 (``FacetRule`` 的源名或目标名; r18dev 自动生成的规则不算) 或重名查重记录 (``FacetDedupReview``) 里: 全部种类;
      (fork) 查重自动生成、还没人判过的待审与撤回的记录不算 (``UNJUDGED_REVIEW_STATUSES``); 整类清理演员时自动合并的记录也不算;
    - 演员: 挂过用户标签 (``ActorUserTag``)、有锁定字段 (手动改过人物字段 / 头像都会加锁)、被明确列入某个演员推送任务、
      用户认定过某站可信 (fork, ``ActorTrustedSite``)、(fork) 名字或别名在待审共演里、有硬证据的变性 / 伪娘标记;
      (fork) 别名行与人物资料 (``raw`` / ``field_sources`` / ``provider_ids`` / ``image_urls``) 是刮削写入的, 整类清理时不算保护
      (用户 12-21 定), 只有带变性 / 伪娘标记 (含只撞名的) 的男演员例外; ``keep_scraped_actors`` 时按旧口径保护 (男演员除外);
      (fork) 用户 12-27 改了 12-21 的口径: 整类清理时, 非男演员资料齐全且刮完 (``_has_complete_profile``) 的保留, 缺头像或缺资料的照旧清;
      还没刮完的非男演员 (有排队 / 运行中的演员刮削, 或还会排重试的站 (``retry_sites``) 请求失败还在等重试) 这次不清. 男演员与 ``keep_scraped_actors`` 不受影响;
      (fork) 展示名只是没有姓的短假名 (``is_short_kana``) 的演员一律不认人物资料、别名行与撞名标记, 也不按「资料齐全」保留,
      查重记录只认用户判过的; 还没刮完的这次同样不清;
    - 系列: 已关联到 DMM 系列清单 (``SeriesCatalogLink.catalog_id`` 非空).
    导演只有名字与收藏位, 没有别的资料列.
    """
    wanted_set = set(kinds)
    wanted = [kind for kind in ORPHAN_KINDS if kind in wanted_set]
    referenced = await _referenced_names(session, wanted, only)
    rule_names, review_names, user_review_names = await _rule_and_review_names(session, wanted_set)
    pushed = await _pushed_actor_ids(session) if FacetKind.ACTOR in wanted_set else set()
    costar_keys = await _pending_costar_keys(session) if FacetKind.ACTOR in wanted_set else set()  # (fork)
    # (fork) 只有整类清理用得上; 影片写入时的局部清理在写锁里, 不查
    bulk_actors = FacetKind.ACTOR in wanted_set and not keep_scraped_actors
    scraping = await _actors_being_scraped(session) if bulk_actors else set()
    retry_counts = await _retry_counts(session) if bulk_actors else {}
    conn = await session.connection()
    restored = await _restored_names(session)  # (fork)
    results: list[OrphanKindScan] = []
    for kind in wanted:
        scan = OrphanKindScan(kind=kind)
        results.append(scan)
        stmt = _candidate_query(kind)
        if only is not None:
            names_only = sorted(set(only.get(kind, ())))
            if not names_only:
                continue
            entity: Any = _ENTITY[kind]
            stmt = stmt.where(entity.name.in_(names_only))
        rows = [row for row in (await conn.execute(stmt)).all() if row.name not in referenced[kind]]
        alias_names: dict[int, list[str]] = {}
        displayed: dict[str, set[int]] = {}
        if kind is FacetKind.ACTOR:
            for chunk in chunks([row.id for row in rows if row.has_alias]):
                for actor_id, alias in (
                    await conn.execute(
                        select(col(ActorAlias.actor_id), col(ActorAlias.name)).where(
                            col(ActorAlias.actor_id).in_(chunk)
                        )
                    )
                ).all():
                    alias_names.setdefault(actor_id, []).append(alias)
            if only is not None and alias_names:
                # (fork) 局部清理只查了被换掉的名字; 别名仍在别的影片名单里的演员不算孤儿, 别名要另查一次.
                extra = {a for names_ in alias_names.values() for a in names_} - set(only.get(kind, ()))
                referenced[kind] |= (await _referenced_names(session, [kind], {kind: extra}))[kind]
            displayed = await _display_holders(conn, {a for names_ in alias_names.values() for a in names_})
        for row in rows:
            # (fork) 别名是另一位演员的展示名时, 影片名单里的这个名字挂的是那一位, 不算引用了这位
            if kind is FacetKind.ACTOR and any(
                a in referenced[kind] and not (displayed.get(a, set()) - {row.id}) for a in alias_names.get(row.id, [])
            ):
                continue
            scan.unreferenced += 1
            reasons: list[str] = []
            if kind is not FacetKind.ACTOR and row.favorite:
                reasons.append(PROTECT_FAVORITE)
            # (fork) 只有名没有姓的短假名演员 (``is_short_kana``): 实体只因某部片只写了名而建, 按这个名字搜到的资料、别名、撞名标记多是别人的;
            # 没有影片引用时这些与程序生成的查重记录都不算保护, 只看用户自己的动作 (判过的查重、规则、标签、锁定、推送、可信站).
            given_only = kind is FacetKind.ACTOR and is_short_kana(row.name)
            if row.name in rule_names.get(kind, ()):
                reasons.append(PROTECT_FACET_RULE)
            # (fork) 整类清理演员时程序自动合并的记录不算保护 (与刮削写入的资料同一口径); 撤销合并与按片合并记忆都容许标准名的演员已不存在.
            user_only = given_only or (kind is FacetKind.ACTOR and not keep_scraped_actors)
            if row.name in (user_review_names if user_only else review_names).get(kind, ()):
                reasons.append(PROTECT_DEDUP_REVIEW)
            if kind is FacetKind.ACTOR:
                if row.user_tagged:
                    reasons.append(PROTECT_USER_TAG)
                if row.locked:
                    reasons.append(PROTECT_LOCKED)
                # (fork) 没有影片引用时刮削写入的人物资料与别名都不保护 (演员都是影片带进来的, 资料随时能重新刮; 用户 12-21 定:
                # 没作品也没有待审引用的女演员清掉; 12-27 起资料齐全、刮完的非男演员另由 ``complete_profile`` 保留, 见下); 男演员只有带变性 / 伪娘标记的仍按标记、资料与别名保护 (``flagged``),
                # 其余演员只认有硬证据的标记 (``flag_backed``; 只撞名的不算). 锁定 / 用户标签 / 推送 / 可信站等用户动作照旧.
                if keep_scraped_actors:
                    flagged = row.flag_backed if given_only else row.flagged
                    scraped_only = (row.male and not flagged) or given_only
                else:
                    flagged = row.flagged if row.male and not given_only else row.flag_backed
                    scraped_only = given_only or not (row.male and flagged)
                if row.match_key in costar_keys or any(
                    match_key(a) in costar_keys for a in alias_names.get(row.id, [])
                ):
                    reasons.append(PROTECT_PENDING_COSTAR)
                if row.has_alias and not scraped_only:
                    reasons.append(PROTECT_ALIASES)
                if row.manual_id:  # (fork)
                    reasons.append(PROTECT_MANUAL_ID)
                if row.id in pushed:
                    reasons.append(PROTECT_PUSHED)
                if row.person and not scraped_only:
                    reasons.append(PROTECT_PERSON)
                if flagged:
                    reasons.append(PROTECT_PERFORMER_FLAG)
                if row.trusted:  # (fork)
                    reasons.append(PROTECT_TRUSTED_SITE)
                if not (keep_scraped_actors or row.male):  # (fork) 用户 12-27
                    if row.id in scraping or _awaiting_retry(row.raw or {}, retry_counts.get(row.id, {}), retry_sites):
                        reasons.append(PROTECT_SCRAPE_PENDING)
                    # 只写名的短假名演员: 按名字搜来的头像 / 生日 / 身材本来就不认 (见上面 ``given_only``), 不能拿系统自己都不信的
                    # 资料证明是真人 (用户 12-27: 缺资料的可能是曾用名或刮削错误的产物), 所以不算资料齐全; 用户手改过的另由锁定保护.
                    elif not given_only and _has_complete_profile(row):
                        reasons.append(PROTECT_COMPLETE_PROFILE)
            if row.name in restored.get(kind, ()):  # (fork)
                reasons.append(PROTECT_RESTORED)
            if kind is FacetKind.SERIES and row.cataloged:
                reasons.append(PROTECT_CATALOG)
            if reasons:
                for reason in reasons:
                    _bump(scan, reason)
                continue
            scan.items.append(OrphanEntity(id=row.id, name=row.name))
    return results


async def _restored_names(session: AsyncSession) -> dict[FacetKind, set[str]]:
    """(fork) 用户放回过的名字, 按种类."""
    names: dict[FacetKind, set[str]] = {}
    conn = await session.connection()
    stmt = select(col(FacetRuleChange.kind), col(FacetRuleChange.source_name)).where(
        col(FacetRuleChange.change) == RESTORED_MARK
    )
    for kind, name in (await conn.execute(stmt)).all():
        names.setdefault(kind, set()).add(name)
    return names


async def _delete_scanned(session: AsyncSession, scans: Iterable[OrphanKindScan], pending: _PendingReviews) -> None:
    """删掉扫描结果里的孤儿, 连同附属行 (演员的别名 / 标记 / 用户标签, 系列的清单关联).
    (fork) ``pending`` 是要一起撤回的待审记录索引 (``_pending_reviews``), 不撤回时传空."""
    for scan in scans:
        ids = [item.id for item in scan.items]
        model = _ENTITY[scan.kind]
        for chunk in chunks(ids):
            if scan.kind is FacetKind.ACTOR:
                await session.exec(sqla_delete(ActorAlias).where(col(ActorAlias.actor_id).in_(chunk)))
                await session.exec(
                    sqla_delete(ActorPerformerFlag).where(col(ActorPerformerFlag.actor_id).in_(chunk))
                )  # (fork)
                await session.exec(sqla_delete(ActorUserTag).where(col(ActorUserTag.actor_id).in_(chunk)))
            elif scan.kind is FacetKind.SERIES:
                await session.exec(sqla_delete(SeriesCatalogLink).where(col(SeriesCatalogLink.series_id).in_(chunk)))
            if scan.kind is FacetKind.ACTOR:  # (fork) 备份按条目比时, 按规矩清掉的不算无故不见
                for row_id, created in (
                    await session.exec(sm_select(col(Actor.id), col(Actor.created_at)).where(col(Actor.id).in_(chunk)))
                ).all():
                    record_actor(row_id, created)
            await session.exec(sqla_delete(model).where(col(model.id).in_(chunk)))
            if scan.kind is FacetKind.ACTOR:  # (fork) 批量删除不触发 ORM 监听, 内存索引要另外通知
                note_actor_rows(session, chunk)
        _withdraw_pending_reviews(session, pending, [item.name for item in scan.items])  # (fork)


def _withdraw_pending_reviews(session: AsyncSession, pending: _PendingReviews, names: Collection[str]) -> None:
    """(fork) 删掉的空条目: 名字在里面的待审记撤回 (不删行, 写明原因), 审核页不留指向不存在条目的卡."""
    gone = set(names)
    for row in _reviews_naming(pending, gone):
        hit = gone.intersection(row.names or [])
        row.status = FacetDedupStatus.WITHDRAWN
        row.reason = f"条目已没有影片, 按空条目清掉: 「{'、'.join(sorted(hit))}」 | {row.reason}"
        row.decided_at = _utcnow()
        session.add(row)


DROPPED_FACET_KINDS: Final[tuple[FacetKind, ...]] = (
    FacetKind.TAG,
    FacetKind.STUDIO,
    FacetKind.PUBLISHER,
    FacetKind.SERIES,
    FacetKind.DIRECTOR,  # (fork) 台账 Q210: 重刮换成同键写法后旧导演不留成 0 部片的空壳
    FacetKind.ACTOR,  # (fork) 名单改掉的名字 (占位、匿名代称、写法变体、男优) 不留成 0 部片的空条目
)
"""影片写入后会顺手清掉旧名字的种类. 导演与演员 (fork) 与标签等一样清, 判定同 ``scan_orphans``: 演员有资料 / 别名 / 用户动过的
照旧保留 (男优除外, 见 ``scan_orphans``), 只删名单改掉后什么都没有的空条目."""


def film_facet_names(meta: Metadata) -> dict[FacetKind, set[str]]:
    """一部影片真值列里各类分类的名字 (``DROPPED_FACET_KINDS``), 写入前取一份, 写入后与新值比出换掉的名字."""
    return {
        FacetKind.TAG: {n for n in meta.tags or [] if n},
        FacetKind.STUDIO: {meta.studio} if meta.studio else set(),
        FacetKind.PUBLISHER: {meta.publisher} if meta.publisher else set(),
        FacetKind.SERIES: {meta.series} if meta.series else set(),
        FacetKind.DIRECTOR: {n for n in meta.directors or [] if n},  # (fork)
        FacetKind.ACTOR: {n for n in meta.actors or [] if n},  # (fork)
    }


async def prune_dropped_facets(
    session: AsyncSession, records: Staged, before: Mapping[FacetKind, Collection[str]], meta: Metadata
) -> dict[FacetKind, list[str]]:
    """这部片写入前有、写入后没有的名字里, 已经没有任何影片在用、用户也没动过的实体删掉 (判定同 ``scan_orphans``).

    在调用方的写事务里做, 不提交; ``records`` 要来自同一会话的 ``staged`` (事务提交后留档才保住, 没提交成则丢掉); 删掉的记进撤销记录; 返回删掉的名字 (留档写不进时这次不清, 返回空). 重刮把打码写法换成完整写法、片商改了写法等, 旧实体不会再留成空壳
    (12-15: 「レ●プ」写法的系列在影片改挂「レイプ」后一直留在系列列表里, 影片数 0)."""
    after = film_facet_names(meta)
    dropped = {
        kind: set(before.get(kind, ())) - after.get(kind, set())
        for kind in DROPPED_FACET_KINDS
        if set(before.get(kind, ())) - after.get(kind, set())
    }
    if not dropped:
        return {}
    await session.flush()
    scans = await scan_orphans(session, dropped.keys(), only=dropped, keep_scraped_actors=True)
    number = meta.number
    if not await prune_recorded(session, scans, records, context=f"写 {number} 时清掉", number=number):
        return {}
    return {scan.kind: [item.name for item in scan.items] for scan in scans if scan.items}


async def _active_task_exists(
    session: AsyncSession, blocking: Collection[TaskType] | None = None, held: Collection[TaskType] = ()
) -> bool:
    """(fork) ``blocking`` 给出时只看这些类型: 运行中的, 加上排队而没被扣住 (``held``) 的."""
    conn = await session.connection()
    condition: ColumnElement[bool] = col(Task.status).in_([TaskStatus.QUEUED, TaskStatus.RUNNING])
    if blocking is not None:
        condition = or_(
            and_(col(Task.status) == TaskStatus.RUNNING, col(Task.type).in_(list(blocking))),
            and_(col(Task.status) == TaskStatus.QUEUED, col(Task.type).in_(list(set(blocking) - set(held)))),
        )
    stmt = select(literal(1)).where(condition).limit(1)
    return (await conn.execute(stmt)).first() is not None


class OrphansRepoMixin(RepositoryMixinBase):
    async def find_orphan_facets(
        self, kinds: Iterable[FacetKind] = ORPHAN_KINDS, *, retry_sites: RetrySites | None = None
    ) -> list[OrphanKindScan]:
        """只读扫描; 不改库."""
        async with self._session() as session:
            return await scan_orphans(session, kinds, retry_sites=retry_sites)

    async def actor_name_holders(self, name: str) -> list[Actor]:
        """(fork) 现在用着这个名字的演员: 展示名或别名与它相同 (按比对键)."""
        key = match_key(name)
        same_name = or_(col(Actor.name) == name, and_(col(Actor.match_key) == key, col(Actor.match_key) != ""))
        same_alias = or_(
            col(ActorAlias.name) == name, and_(col(ActorAlias.match_key) == key, col(ActorAlias.match_key) != "")
        )
        aliased = select(col(ActorAlias.actor_id)).where(same_alias)
        async with self._session() as session:
            stmt = sm_select(Actor).where(or_(same_name, col(Actor.id).in_(aliased))).order_by(col(Actor.id))
            return list((await session.exec(stmt)).all())

    async def is_name_ruled(self, kind: FacetKind, name: str) -> bool:
        """(fork) 这个名字现在由分类规则改名或屏蔽."""
        async with self._session() as session:
            conn = await session.connection()
            ruled = select(col(FacetRule.id)).where(col(FacetRule.kind) == kind, col(FacetRule.source_name) == name)
            return (await conn.execute(ruled.limit(1))).first() is not None

    async def has_active_tasks(
        self, blocking: Collection[TaskType] | None = None, held: Collection[TaskType] = ()
    ) -> bool:
        """有任何排队或运行中的任务; (fork) 参数见 ``_active_task_exists``."""
        async with self._session() as session:
            return await _active_task_exists(session, blocking, held)

    async def delete_orphan_facets(
        self,
        kinds: Iterable[FacetKind] = ORPHAN_KINDS,
        *,
        origin: str = "user",
        blocking: Collection[TaskType] | None = None,  # (fork)
        held: Collection[TaskType] = (),  # (fork)
        retry_sites: RetrySites | None = None,  # (fork)
        expect: Callable[[list[OrphanKindScan]], None] | None = None,  # (fork)
    ) -> list[OrphanKindScan]:
        """单个写事务内: 先确认没有任何排队 / 运行中的任务 (有则 ``OrphanCleanupBusy``; (fork) 定期清理用 ``blocking`` / ``held``
        只挡会改分类引用的任务), 再重新扫描并删除孤儿
        (含别名行 / 系列清单关联等附属行); 返回这次事务内扫描到并已删除的结果 (``items`` 即被删的).
        (fork) 删之前记进撤销记录, 放回见修改记录.

        图片: 演员头像只存 URL (``image_urls``), 本地缓存在 ``Resource`` 按 URL 共享, 现有的删除分类路径也不回收它, 这里同样不动.
        """
        async with self._write_session() as session:
            await acquire_write_lock(session)
            if await _active_task_exists(session, blocking, held):
                raise OrphanCleanupBusy
            scans = await scan_orphans(session, kinds, retry_sites=retry_sites)
            if expect is not None:  # (fork) 与用户看到的不一样就抛, 事务回滚
                expect(scans)
            async with staged(session) as records:
                await _delete_recorded(session, scans, records, origin)
                await records.commit()
        return scans
