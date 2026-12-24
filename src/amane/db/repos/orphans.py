"""孤儿分类实体: 没有任何影片引用、且用户没动过的标签 / 演员 / 导演 / 制作商 / 发行商 / 系列.

维护接口 (``api/routes/maintenance.py``) 按整类查找与删除; 影片写入后 ``prune_dropped_facets`` 只看这部片刚换掉的名字
(重刮把系列名从打码写法换成完整写法等, 旧实体随之没了影片), 两处共用同一套判定, 删除都在写事务内判定.
用户标签 (``UserTag``) 是用户自建的, 不在范围内.
"""

from collections.abc import Callable, Collection, Iterable, Mapping
from dataclasses import dataclass, field
from typing import Any, Final

from sqlalchemy import ColumnElement, and_, exists, func, literal, or_, select, text
from sqlalchemy import delete as sqla_delete
from sqlmodel import SQLModel, col
from sqlmodel import select as sm_select
from sqlmodel.ext.asyncio.session import AsyncSession

from ...aggregate.actor_dup import is_short_kana  # (fork)
from ...enums import ActorField, ActorGender  # (fork)
from ...performer_flag.kinds import FlagLevel  # (fork)
from ...utils.name_key import match_key  # (fork)
from ..actor_trust_models import ActorTrustedSite  # (fork)
from ..models import (
    Actor,
    ActorAlias,
    ActorCorrection,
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
from ..repo_types import _utcnow  # (fork)
from .actor_protections import MANUAL_ID_KIND  # (fork)
from .base import RepositoryMixinBase, acquire_write_lock, chunks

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
RESTORED_MARK: Final = "orphan_restored"
"""(fork) ``FacetRuleChange.change``: 放回过的名字记在分类修改记录里 (``source_name`` 是名字)."""
UNJUDGED_REVIEW_STATUSES: Final = (FacetDedupStatus.PENDING, FacetDedupStatus.WITHDRAWN)
"""(fork) 查重自动生成、还没人判过的待审与撤回的记录: 不算用户动过, 不挡空条目清理 (清理时把指向它的待审一起撤回, ``_withdraw_pending_reviews``)."""


class OrphanCleanupBusy(Exception):
    """删除时队列里有排队或运行中的任务."""


class OrphanRestoreConflict(Exception):
    """(fork) 同名条目已经在库里."""


@dataclass(frozen=True, slots=True)
class OrphanEntity:
    id: int
    name: str


@dataclass(slots=True)
class OrphanKindScan:
    """一类实体的扫描结果: ``items`` 是可删的孤儿; ``protected`` 是没有影片引用但因用户动过而保留的, 按原因计数 (一个实体可有多个原因)."""

    kind: FacetKind
    items: list[OrphanEntity] = field(default_factory=list)
    unreferenced: int = 0
    protected: dict[str, int] = field(default_factory=dict)
    archived: list[dict[str, Any]] = field(default_factory=list)
    """真删时被删实体的整行 (JSON 友好, 含演员的别名 / 标记 / 用户标签行), 供调用方留档; 只读扫描时为空."""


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
      (fork) 展示名只是没有姓的短假名 (``is_short_kana``) 的演员一律不认人物资料、别名行与撞名标记, 查重记录只认用户判过的;
    - 系列: 已关联到 DMM 系列清单 (``SeriesCatalogLink.catalog_id`` 非空).
    导演只有名字与收藏位, 没有别的资料列.
    """
    wanted_set = set(kinds)
    wanted = [kind for kind in ORPHAN_KINDS if kind in wanted_set]
    referenced = await _referenced_names(session, wanted, only)
    rule_names, review_names, user_review_names = await _rule_and_review_names(session, wanted_set)
    pushed = await _pushed_actor_ids(session) if FacetKind.ACTOR in wanted_set else set()
    costar_keys = await _pending_costar_keys(session) if FacetKind.ACTOR in wanted_set else set()  # (fork)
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
                # 没作品也没有待审引用的女演员清掉); 男演员只有带变性 / 伪娘标记的仍按标记、资料与别名保护 (``flagged``),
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


def _children(entity: str) -> list[tuple[str, str]]:
    """(fork) 外键指向 ``entity`` 表的 (表, 列): 删条目时会连带删掉的行."""
    return sorted(
        (table.name, fk.parent.name)
        for table in SQLModel.metadata.tables.values()
        for fk in table.foreign_keys
        if fk.column.table.name == entity
    )


async def _raw_rows(session: AsyncSession, table: str, column: str, value: int) -> list[dict[str, Any]]:
    """(fork) 库里原样的行 (不经类型转换, 放回时原样写回). 表名与列名取自模型定义."""
    conn = await session.connection()
    result = await conn.execute(text(f'SELECT * FROM "{table}" WHERE "{column}" = :v'), {"v": value})
    return [dict(row) for row in result.mappings().all()]


async def _archive_rows(session: AsyncSession, scan: OrphanKindScan) -> list[dict[str, Any]]:
    """被删实体的整行, 删之前取, 供留档与放回. ``raw`` / ``children`` 是库里原样的行 (实体与外键连带的全部行);
    其余键是实体字段的 JSON 写法 (演员另带 ``aliases`` / ``user_tags``), 便于人看."""
    model = _ENTITY[scan.kind]
    table = str(model.__tablename__)
    rows: list[dict[str, Any]] = []
    for chunk in chunks([item.id for item in scan.items]):
        for entity in await session.exec(sm_select(model).where(col(model.id).in_(chunk))):
            assert entity.id is not None
            row: dict[str, Any] = entity.model_dump(mode="json")
            if scan.kind is FacetKind.ACTOR:
                aliases = await session.exec(sm_select(ActorAlias).where(col(ActorAlias.actor_id) == entity.id))
                row["aliases"] = [a.model_dump(mode="json") for a in aliases]
                tags = await session.exec(sm_select(ActorUserTag).where(col(ActorUserTag.actor_id) == entity.id))
                row["user_tags"] = [t.model_dump(mode="json") for t in tags]
            row["raw"] = (await _raw_rows(session, table, "id", entity.id))[0]
            row["children"] = {
                child: found
                for child, column in _children(table)
                if (found := await _raw_rows(session, child, column, entity.id))
            }
            rows.append(row)
    return rows


async def _insert_raw(session: AsyncSession, table: str, row: Mapping[str, Any]) -> int:
    """(fork) 原样写回一行 (现在的表里没有的列丢掉); 返回新行的 rowid, 撞唯一键没写进去返回 0."""
    conn = await session.connection()
    present = {r[1] for r in (await conn.execute(text(f'PRAGMA table_info("{table}")'))).all()}
    columns = [c for c in row if c in present]
    names = ", ".join(f'"{c}"' for c in columns)
    marks = ", ".join(f":p{i}" for i in range(len(columns)))
    result = await conn.execute(
        text(f'INSERT OR IGNORE INTO "{table}" ({names}) VALUES ({marks})'),
        {f"p{i}": row[c] for i, c in enumerate(columns)},
    )
    return (result.lastrowid or 0) if result.rowcount else 0


async def _delete_scanned(session: AsyncSession, scans: Iterable[OrphanKindScan], *, archive: bool = False) -> None:
    """删掉扫描结果里的孤儿, 连同附属行 (演员的别名 / 标记 / 用户标签, 系列的清单关联); ``archive`` 时先把整行存进 ``scan.archived``."""
    for scan in scans:
        ids = [item.id for item in scan.items]
        model = _ENTITY[scan.kind]
        if archive:
            scan.archived = await _archive_rows(session, scan)
        for chunk in chunks(ids):
            if scan.kind is FacetKind.ACTOR:
                await session.exec(sqla_delete(ActorAlias).where(col(ActorAlias.actor_id).in_(chunk)))
                await session.exec(
                    sqla_delete(ActorPerformerFlag).where(col(ActorPerformerFlag.actor_id).in_(chunk))
                )  # (fork)
                await session.exec(sqla_delete(ActorUserTag).where(col(ActorUserTag.actor_id).in_(chunk)))
            elif scan.kind is FacetKind.SERIES:
                await session.exec(sqla_delete(SeriesCatalogLink).where(col(SeriesCatalogLink.series_id).in_(chunk)))
            await session.exec(sqla_delete(model).where(col(model.id).in_(chunk)))
        await _withdraw_pending_reviews(session, scan.kind, [item.name for item in scan.items])  # (fork)


async def _withdraw_pending_reviews(session: AsyncSession, kind: FacetKind, names: Collection[str]) -> None:
    """(fork) 删掉的空条目: 名字在里面的待审记撤回 (不删行, 写明原因), 审核页不留指向不存在条目的卡."""
    gone = set(names)
    if not gone:
        return
    stmt = sm_select(FacetDedupReview).where(
        col(FacetDedupReview.kind) == kind, col(FacetDedupReview.status) == FacetDedupStatus.PENDING
    )
    for row in (await session.exec(stmt)).all():
        hit = gone.intersection(row.names or [])
        if hit:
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
    session: AsyncSession, before: Mapping[FacetKind, Collection[str]], meta: Metadata
) -> dict[FacetKind, list[str]]:
    """这部片写入前有、写入后没有的名字里, 已经没有任何影片在用、用户也没动过的实体删掉 (判定同 ``scan_orphans``).

    在调用方的写事务里做, 不提交; 返回删掉的名字. 重刮把打码写法换成完整写法、片商改了写法等, 旧实体不会再留成空壳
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
    await _delete_scanned(session, scans)
    return {scan.kind: [item.name for item in scan.items] for scan in scans if scan.items}


async def _active_task_exists(session: AsyncSession) -> bool:
    conn = await session.connection()
    stmt = select(literal(1)).where(col(Task.status).in_([TaskStatus.QUEUED, TaskStatus.RUNNING])).limit(1)
    return (await conn.execute(stmt)).first() is not None


class OrphansRepoMixin(RepositoryMixinBase):
    async def find_orphan_facets(self, kinds: Iterable[FacetKind] = ORPHAN_KINDS) -> list[OrphanKindScan]:
        """只读扫描; 不改库."""
        async with self._session() as session:
            return await scan_orphans(session, kinds)

    async def has_active_tasks(self) -> bool:
        """有任何排队或运行中的任务."""
        async with self._session() as session:
            return await _active_task_exists(session)

    async def delete_orphan_facets(
        self,
        kinds: Iterable[FacetKind] = ORPHAN_KINDS,
        before_commit: Callable[[list[OrphanKindScan]], None] | None = None,
    ) -> list[OrphanKindScan]:
        """单个写事务内: 先确认没有任何排队 / 运行中的任务 (有则 ``OrphanCleanupBusy``), 再重新扫描并删除孤儿
        (含别名行 / 系列清单关联等附属行); 返回这次事务内扫描到并已删除的结果 (``items`` 即被删的).

        图片: 演员头像只存 URL (``image_urls``), 本地缓存在 ``Resource`` 按 URL 共享, 现有的删除分类路径也不回收它, 这里同样不动.
        """
        async with self._write_session() as session:
            await acquire_write_lock(session)
            if await _active_task_exists(session):
                raise OrphanCleanupBusy
            scans = await scan_orphans(session, kinds)
            await _delete_scanned(session, scans, archive=True)
            if before_commit is not None:  # (fork) 留档在提交前写: 抛了就整个事务回滚
                before_commit(scans)
            await session.commit()
        return scans

    async def restore_orphan(self, kind: FacetKind, row: Mapping[str, Any]) -> tuple[int, int]:
        """(fork) 按留档里的一行放回条目与连带行, 并记下「放回过」(之后不再当空条目清). 返回 ``(条目 id, 没写回的连带行数)``;
        原 id 被占用时条目换新 id, 连带行一律换新行号 (腾出的行号可能已被别的行用了).

        同名条目已在库里抛 ``OrphanRestoreConflict``. 连带行指向的别的对象已经没了的 (系列清单关联的清单等) 跳过, 与撞唯一键
        写不进去的一起计数."""
        model = _ENTITY[kind]
        table = str(model.__tablename__)
        raw = dict(row["raw"])
        async with self._write_session() as session:
            await acquire_write_lock(session)
            if (await session.exec(sm_select(model).where(col(model.name) == raw["name"]))).first() is not None:
                raise OrphanRestoreConflict(raw["name"])
            if await session.get(model, raw["id"]) is not None:
                del raw["id"]
            new_id = raw.get("id") or 0
            inserted = await _insert_raw(session, table, raw)
            if not inserted:
                raise OrphanRestoreConflict(raw["name"])
            new_id = new_id or inserted
            missing = 0
            conn = await session.connection()
            columns = dict(_children(table))
            for child, rows in row.get("children", {}).items():
                if child not in columns:
                    missing += len(rows)
                    continue
                for found in rows:
                    values = {**found, columns[child]: new_id}
                    values.pop("id", None)
                    if child == "series_catalog_links" and values.get("catalog_id") is not None:
                        alive = await conn.execute(
                            text("SELECT 1 FROM series_catalogs WHERE id = :v"), {"v": values["catalog_id"]}
                        )
                        if alive.first() is None:
                            missing += 1
                            continue
                    if not await _insert_raw(session, child, values):
                        missing += 1
            session.add(FacetRuleChange(kind=kind, source_name=raw["name"], change=RESTORED_MARK, created_at=_utcnow()))
            await session.commit()
        return new_id, missing
