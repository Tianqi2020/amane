"""名字→演员的唯一解析入口 (``resolve_actor_by_name``).

展示名精确命中优先; 否则别名唯命中; 再否则 (仅刮削路径、名字含汉字或假名) 展示名或别名的比对键唯命中
(只命中展示名、且有多个同键重复实体时取影片最多的); 歧义或无命中时以该名字本身 get-or-create
展示名实体, 禁止归给任一共享候选. block 判定不在此层, 由调用方在解析前后各查一次.
"""

from __future__ import annotations

from collections.abc import Collection, Mapping
from typing import TYPE_CHECKING

from sqlalchemy import event
from sqlalchemy.orm import Mapper, Session, SessionTransaction, object_session
from sqlmodel import col, func, select
from sqlmodel.ext.asyncio.session import AsyncSession

from ..aggregate.actor_dup import normalize_provider_ids
from ..enums import ActorGender
from ..utils.jp_variants import MAX_VARIANTS_PER_ACTOR, old_form_variants, standard_variants
from ..utils.name_key import has_han_or_kana
from ..utils.name_key import match_key as compute_match_key
from .models import Actor, ActorAlias, MetadataActor

if TYPE_CHECKING:
    from sqlalchemy.engine import Connection

#: 写会话 ``info`` 里记录本事务新建的演员 id (``set[int]``) 的键.
#: 记录挂在 Actor 的 ORM ``after_insert`` 事件上, 不依赖调用方走哪个函数: ``resolve_actor_by_name``、批量 get-or-create
#: (``_ensure_named_entities``)、合并撤销重建 (``_restore_source_actors``) 等只要插入了 Actor 行就会记上.
#: ``Repository._write_session`` 的提交前钩子取走它, 在同一事务里为新演员入队 ACTOR_SCRAPE (回滚时一起撤销).
CREATED_ACTORS_KEY = "created_actor_ids"

#: 写会话 ``info`` 里「名字变得可以解析到演员实体了」的名字集合 (``set[str]``): 新建了展示名实体、新增了别名、展示名互换.
#: 提交前钩子 (``Repository._enqueue_created_actors``) 取走它, 为影片名单里还有这个名字却没挂上演员实体的影片 (旧 NFO 独有的名字, Q185)
#: 补挂关联行 (``facet_helpers.relink_unlinked_actor_names``), 与写入同一事务.
RELINK_NAMES_KEY = "relink_actor_names"

#: 写会话 ``info`` 里「性别刚从未知定下来、或新挂上了影片」的演员 id 集合 (``set[int]``); 提交前钩子据此给身份没定的演员排一次
#: 「用已存快照重算身份」的离线演员刮削 (``ActorScrapePayload.offline``).
IDENTITY_RECHECK_KEY = "identity_recheck_actor_ids"


@event.listens_for(Session, "after_soft_rollback")
def _forget_created_actors(session: Session, previous_transaction: SessionTransaction) -> None:
    """整个事务回滚后, 本事务里记下的新演员 id 作废 (行已不在, 不能入队); SAVEPOINT 的回滚不清, 外层事务仍有效."""
    if not previous_transaction.nested:
        session.info.pop(CREATED_ACTORS_KEY, None)
        session.info.pop(RELINK_NAMES_KEY, None)
        session.info.pop(IDENTITY_RECHECK_KEY, None)


@event.listens_for(Session, "after_rollback")
def _forget_created_actors_on_db_rollback(session: Session) -> None:
    """真正的数据库回滚之后同样作废 (与 ``after_soft_rollback`` 互为保险)."""
    session.info.pop(CREATED_ACTORS_KEY, None)
    session.info.pop(RELINK_NAMES_KEY, None)
    session.info.pop(IDENTITY_RECHECK_KEY, None)


@event.listens_for(Actor, "after_insert")
def _record_created_actor(_mapper: Mapper[Actor], _connection: Connection, target: Actor) -> None:
    session = object_session(target)
    if session is not None and target.id is not None:
        session.info.setdefault(CREATED_ACTORS_KEY, set()).add(target.id)
        session.info.setdefault(RELINK_NAMES_KEY, set()).add(target.name)


@event.listens_for(MetadataActor, "after_insert")
def _record_linked_actor(_mapper: Mapper[MetadataActor], _connection: Connection, target: MetadataActor) -> None:
    """新挂上了影片: 影片多了, 身份没定的演员的作品比对依据变了."""
    session = object_session(target)
    if session is not None:
        session.info.setdefault(IDENTITY_RECHECK_KEY, set()).add(target.actor_id)


@event.listens_for(Actor.gender, "set")
def _record_gender_learned(target: Actor, value: object, old: object, _initiator: object) -> None:
    """性别从未知定下来 (用户手填、刮削回填): 之前因性别未知而没法核对的站现在可以重新核对."""
    session = object_session(target)
    if session is None or target.id is None or old != ActorGender.UNKNOWN or value in (ActorGender.UNKNOWN, None):
        return
    session.info.setdefault(IDENTITY_RECHECK_KEY, set()).add(target.id)


async def list_actor_aliases(session: AsyncSession, actor_id: int) -> list[str]:
    """按 position 保序; 不含展示名."""
    stmt = (
        select(ActorAlias.name)
        .where(ActorAlias.actor_id == actor_id)
        .order_by(col(ActorAlias.position), col(ActorAlias.id))
    )
    return list((await session.exec(stmt)).all())


async def build_actor_lookup_names(session: AsyncSession, actor: Actor) -> list[str]:
    """展示名在前, 随后别名行按 position, 最后是这些名字的日文异体字写法 (``竹內`` -> ``竹内``, 全演员合计不超过 ``MAX_VARIANTS_PER_ACTOR`` 个).

    异体字写法只用来查站点, 不写回演员名, 也不进别名; 排在所有真名之后, 站点先试真名再试变体.
    """
    names = [actor.name, *await list_actor_aliases(session, actor.id or 0)]
    seen = set(names)
    variants: list[str] = []
    # 名额先给所有名字的「异体字 -> 标准字」, 再给标准字 -> 旧字体: 前者命中率高, 不被前面名字的旧字体挤掉.
    for pick in (standard_variants, old_form_variants):
        for name in names:
            for variant in pick(name):
                if variant not in seen and len(variants) < MAX_VARIANTS_PER_ACTOR:
                    seen.add(variant)
                    variants.append(variant)
    return [*names, *variants]


_ID_LINK_KEYS = ("minnano", "javdb", "theporndb", "avbase")
"""同名命中的几个实体按站点 id 认同一人时看的键 (人物页 id; 不看 wikidata / 社交账号: 名字搜出来的页面常有张冠李戴)."""
_ID_LINK_MIN = 2
"""至少这么多个键的 id 一致 (且没有任何一个键不同) 才算同一人: 单个站的 id 可能是合集页或搜错的页面."""


def _same_by_site_ids(a: Actor, b: Actor) -> bool:
    ids_a, ids_b = normalize_provider_ids(a.provider_ids or {}), normalize_provider_ids(b.provider_ids or {})
    shared = [k for k in _ID_LINK_KEYS if k in ids_a and k in ids_b]
    return len(shared) >= _ID_LINK_MIN and all(ids_a[k] == ids_b[k] for k in shared)


def same_person_by_site_ids(a: Actor, b: Actor) -> bool:
    """两个实体的人物页 id (``_ID_LINK_KEYS``) 至少两个键一致、没有不同的: 重复建档的同一人 (只看站点 id, 不看名字 / 别名)."""
    return _same_by_site_ids(a, b)


def _conflicting_site_ids(a: Actor, b: Actor) -> bool:
    """两个实体在人物页 id 的键 (``_ID_LINK_KEYS``) 上有不同的、且没有任何一个键一致: 资料站把它们当作两个人, 名字 / 别名撞上也不能连成一人.
    有键不同但另有键一致的 (重复建档的同一人, 只有个别站的页面不同), 不算冲突."""
    ids_a, ids_b = normalize_provider_ids(a.provider_ids or {}), normalize_provider_ids(b.provider_ids or {})
    shared = [k for k in _ID_LINK_KEYS if k in ids_a and k in ids_b]
    return any(ids_a[k] != ids_b[k] for k in shared) and not any(ids_a[k] == ids_b[k] for k in shared)


def holders_are_one_person(found: Mapping[int, Actor], aliases_of: Mapping[int, set[str]]) -> bool:
    """同名 (展示名或别名) 命中的几个实体是不是同一个人, 读写两条路径共用 (``actor_entities_with_ambiguity`` / ``resolve_actor_by_name``).

    两条连线, 全部连成一个整体才算: 一个实体的展示名恰好是另一个实体的别名 (是两个以上其它实体的别名时不连); 两个实体的站点 id (``_ID_LINK_KEYS``) 至少两个键一致且没有不同的
    (重复建档的同一人: 刮削把同一个资料站页面挂到了新建的短名实体上, 与原实体共用 minnano / avbase 页面).
    """
    ids = list(found)
    parent = {i: i for i in ids}

    def root(i: int) -> int:
        while parent[i] != i:
            parent[i] = parent[parent[i]]
            i = parent[i]
        return i

    for a in ids:
        # 展示名同时是两个以上其它实体的别名 (歧义名): 它连不出「是谁」, 这条连线一条都不加 (不传递); 站点 id 的连线不受影响
        by_name = [b for b in ids if b != a and found[a].name in aliases_of.get(b, ())]
        links = by_name if len(by_name) == 1 else []
        links += [b for b in ids if b != a and _same_by_site_ids(found[a], found[b])]
        for b in links:
            if not _conflicting_site_ids(
                found[a], found[b]
            ):  # 站点 id 冲突的两个实体不经名字连线 (STSK-143: 别名撞名不是同一人)
                parent[root(a)] = root(b)
    if len({root(i) for i in ids}) != 1:
        return False
    # 连成一片之后里面仍有 id 冲突的一对 (经第三者传递): 也不是同一人
    return not any(_conflicting_site_ids(found[a], found[b]) for a in ids for b in ids if a < b)


async def resolve_actor_by_name(
    session: AsyncSession,
    name: str,
    *,
    by_key: bool = False,
    create: bool = True,
    co_names: Collection[str] = (),  # (fork)
) -> Actor | None:
    """空名返回 None. 歧义或无命中时以该名字新建展示名实体; ``create=False`` 时不建 (返回 ``None``).

    ``by_key`` 只在刮削 (自动写入) 路径打开; 名字没有汉字或假名时也不按比对键解析 (``AIKA`` 与 ``Aika`` 不自动认成同一人).
    ``co_names`` (fork): 同一个署名里括号给出的别的写法 (``ERIKA（モカ、MOKA）`` 的 ``モカ`` ``MOKA``); 一个署名里的几个写法是同一个人,
    所以同时拥有名字与其中某个写法 (展示名或别名) 的演员优先: 展示名命中的演员没有任何一个括号写法、而别名拥有者里恰有一位有时归她;
    名字是多个演员共用的别名时, 拥有者里恰有一位有括号写法时归她. 名字是几位演员共用的泛称 (至少两位演员有这个写法)、
    谁都没有两个写法、而括号写法只指向一位演员时, 也归她 (泛称说明不了是谁, 括号里的写法能). 其余情况不变.
    """
    if not name:
        return None
    holders = await _actor_ids_holding(session, co_names) if co_names else set()  # (fork)
    # 展示名精确命中
    existing = (await session.exec(select(Actor).where(Actor.name == name))).first()
    if existing is not None:
        if (
            holders and existing.id not in holders
        ):  # (fork) 同名的另一条没有括号写法: 看别名拥有者里有没有同时有两个写法的
            owners = {
                int(i) for i in (await session.exec(select(ActorAlias.actor_id).where(ActorAlias.name == name))).all()
            }
            both = owners & holders
            if len(both) == 1 and (better := await session.get(Actor, next(iter(both)))) is not None:
                return better
            if (not both and owners - {existing.id} and len(holders) == 1) and (
                better := await session.get(Actor, next(iter(holders)))
            ) is not None:
                return better  # 泛称: 括号写法只指向一位演员
        return existing
    # 别名唯命中
    rows = (await session.exec(select(ActorAlias.actor_id).where(ActorAlias.name == name))).all()
    ids = {int(i) for i in rows}
    if (
        len(ids) > 1 and holders
    ):  # (fork) 共用别名: 用署名里括号的别的写法缩小; 拥有者都没有时括号写法只指向一位演员也归她
        ids = ids & holders or (holders if len(holders) == 1 else ids)
    if len(ids) == 1:
        actor = await session.get(Actor, next(iter(ids)))
        if actor is not None:
            return actor
    if len(ids) > 1 and await _alias_holders_are_one_person(session, ids):
        # 别名命中的几个实体其实是同一人的重复建档: 取影片最多的, 不再引出第三条 (与读路径 ``actor_entities_with_ambiguity`` 同一口径)
        actor = await session.get(Actor, await _fullest_actor_id(session, ids))
        if actor is not None:
            return actor
    # 比对键唯命中 (展示名或别名只差全半角、空白、标点): 歧义同样不猜
    key = compute_match_key(name) if by_key and has_han_or_kana(name) else ""
    if key:
        by_name = (await session.exec(select(Actor.id).where(Actor.match_key == key))).all()
        by_alias = (await session.exec(select(ActorAlias.actor_id).where(ActorAlias.match_key == key))).all()
        key_ids = {int(i) for i in by_name if i is not None} | {int(i) for i in by_alias}
        if not by_alias and len(key_ids) > 1:
            # 已有的重复实体 (展示名只差写法) 不能再引出第三个: 取影片最多的, 打平取 id 最小; 别名也命中的仍按歧义处理.
            key_ids = {await _fullest_actor_id(session, key_ids)}
        if len(key_ids) == 1:
            actor = await session.get(Actor, next(iter(key_ids)))
            if actor is not None:
                return actor
    # 歧义或无命中: 以该名字本身新建展示名实体
    if not create:
        return None
    actor = Actor(name=name)
    session.add(actor)
    await session.flush()
    return actor


async def _alias_holders_are_one_person(session: AsyncSession, ids: set[int]) -> bool:
    actors = (await session.exec(select(Actor).where(col(Actor.id).in_(sorted(ids))))).all()
    found = {a.id: a for a in actors if a.id is not None}
    if len(found) != len(ids):
        return False
    aliases_of: dict[int, set[str]] = {}
    for actor_id, name in (
        await session.exec(
            select(ActorAlias.actor_id, ActorAlias.name).where(col(ActorAlias.actor_id).in_(sorted(ids)))
        )
    ).all():
        aliases_of.setdefault(int(actor_id), set()).add(name)
    return holders_are_one_person(found, aliases_of)


async def _actor_ids_holding(session: AsyncSession, names: Collection[str]) -> set[int]:
    """(fork) 展示名或别名是 ``names`` 之一的演员 id."""
    wanted = sorted({n for n in names if n})
    if not wanted:
        return set()
    by_name = (await session.exec(select(Actor.id).where(col(Actor.name).in_(wanted)))).all()
    by_alias = (await session.exec(select(ActorAlias.actor_id).where(col(ActorAlias.name).in_(wanted)))).all()
    return {int(i) for i in by_name if i is not None} | {int(i) for i in by_alias}


async def _fullest_actor_id(session: AsyncSession, actor_ids: set[int]) -> int:
    """影片最多的演员 id, 打平取 id 最小."""
    rows = (
        await session.exec(
            select(MetadataActor.actor_id, func.count())
            .where(col(MetadataActor.actor_id).in_(sorted(actor_ids)))
            .group_by(col(MetadataActor.actor_id))
        )
    ).all()
    counts = {int(actor_id): int(n) for actor_id, n in rows}
    return min(actor_ids, key=lambda actor_id: (-counts.get(actor_id, 0), actor_id))


async def lookup_actors_by_name(session: AsyncSession, name: str) -> list[Actor]:
    """只读候选, 不创建实体. 展示名命中在前; 多命中即共享别名歧义."""
    if not name:
        return []
    found: list[Actor] = []
    # 展示名命中
    display = (await session.exec(select(Actor).where(Actor.name == name))).first()
    if display is not None:
        found.append(display)
    # 别名行命中 (去重)
    rows = (
        await session.exec(
            select(Actor)
            .join(ActorAlias, col(ActorAlias.actor_id) == col(Actor.id))
            .where(col(ActorAlias.name) == name)
            .order_by(col(Actor.id))
        )
    ).all()
    seen = {a.id for a in found}
    for actor in rows:
        if actor.id not in seen:
            found.append(actor)
            seen.add(actor.id)
    return found


async def find_actors_like_name(session: AsyncSession, name: str, *, exclude_id: int | None = None) -> list[Actor]:
    """展示名或别名与 ``name`` 相同、或比对键相等 (名字含汉字或假名时) 的演员, 按 id 升序去重; 只读."""
    if not name:
        return []
    ids = {int(i) for i in (await session.exec(select(Actor.id).where(Actor.name == name))).all() if i is not None}
    ids.update(int(i) for i in (await session.exec(select(ActorAlias.actor_id).where(ActorAlias.name == name))).all())
    key = compute_match_key(name) if has_han_or_kana(name) else ""
    if key:
        ids.update(int(i) for i in (await session.exec(select(Actor.id).where(Actor.match_key == key))).all() if i)
        ids.update(
            int(i) for i in (await session.exec(select(ActorAlias.actor_id).where(ActorAlias.match_key == key))).all()
        )
    if exclude_id is not None:
        ids.discard(exclude_id)
    if not ids:
        return []
    return list((await session.exec(select(Actor).where(col(Actor.id).in_(sorted(ids))).order_by(col(Actor.id)))).all())
