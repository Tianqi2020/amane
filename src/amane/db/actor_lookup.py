"""名字→演员的唯一解析入口 (``resolve_actor_by_name``).

展示名精确命中优先; 否则别名唯命中; 再否则 (仅刮削路径、名字含汉字或假名) 展示名或别名的比对键唯命中
(只命中展示名、且有多个同键重复实体时取影片最多的); 歧义或无命中时以该名字本身 get-or-create
展示名实体, 禁止归给任一共享候选. block 判定不在此层, 由调用方在解析前后各查一次.
"""

from __future__ import annotations

import unicodedata
from collections.abc import Collection
from typing import TYPE_CHECKING

from sqlalchemy import event
from sqlalchemy.orm import Mapper, Session, SessionTransaction, object_session
from sqlmodel import col, func, select
from sqlmodel.ext.asyncio.session import AsyncSession

from ..enums import ActorGender
from ..parsing.actor_name import year_marked_base  # (fork)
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
    """展示名在前 ((fork) 展示名带年份的旧写法除外, 它排最前), 随后别名行按 position, 最后是这些名字的日文异体字写法 (``竹內`` -> ``竹内``, 全演员合计不超过 ``MAX_VARIANTS_PER_ACTOR`` 个).

    异体字写法只用来查站点, 不写回演员名, 也不进别名; 排在所有真名之后, 站点先试真名再试变体.
    """
    names = [actor.name, *await list_actor_aliases(session, actor.id or 0)]
    # (fork) 带年份的别名 (``佐々木玲奈(2013)``, 展示名去掉年份前的写法) 排最前: 光有名字可能查到同名另一个人的页面
    names = sorted(names, key=lambda n: year_marked_base(n) != actor.name)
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


async def resolve_actor_by_name(
    session: AsyncSession,
    name: str,
    *,
    by_key: bool = False,
    create: bool = True,
    co_names: Collection[str] = (),  # (fork)
) -> Actor | None:
    """空名返回 None. 歧义或无命中时以该名字新建展示名实体; ``create=False`` 时不建 (返回 ``None``).

    ``by_key`` 只在刮削 (自动写入) 路径打开; 名字没有汉字或假名时也不按比对键解析 (``AIKA`` 与 ``Aika`` 不自动认成同一人), (fork) 只差全角 / 半角的除外.
    ``co_names`` (fork): 同一个署名里括号给出的别的写法 (``ERIKA（モカ、MOKA）`` 的 ``モカ`` ``MOKA``); 一个署名里的几个写法是同一个人,
    所以同时拥有名字与其中某个写法 (展示名或别名) 的演员优先: 展示名命中的演员没有任何一个括号写法、而别名拥有者里恰有一位有时归她;
    名字是多个演员共用的别名时, 拥有者里恰有一位有括号写法时归她. 名字是几位演员共用的泛称 (至少两位演员有这个写法)、
    谁都没有两个写法、而括号写法只指向一位演员时, 也归她 (泛称说明不了是谁, 括号里的写法能). 展示名命中的名字另有至少两位演员当别名用 (泛称,
    与 ``actor_stage_name.alias_is_shared`` 同口径)、括号写法恰是另一位演员的展示名时归那一位, 不看泛称实体自己身上有没有括号写法
    (泛称实体的别名多是以前别人的署名并进来的). 其余情况不变.
    """
    if not name:
        return None
    holders = await _actor_ids_holding(session, co_names) if co_names else set()  # (fork)
    # 展示名精确命中
    existing = (await session.exec(select(Actor).where(Actor.name == name))).first()
    if existing is not None:
        if not holders:
            return existing
        owners = {  # (fork)
            int(i) for i in (await session.exec(select(ActorAlias.actor_id).where(ActorAlias.name == name))).all()
        }
        if len(owners - {existing.id}) >= 2 and (shown := await _sole_display_holder(session, co_names, existing)):
            return shown  # 泛称: 括号写法恰是另一位演员的展示名
        if existing.id not in holders:  # (fork) 同名的另一条没有括号写法: 看别名拥有者里有没有同时有两个写法的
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
    # (fork) 拉丁字母名只差全角 / 半角 (``ＡＳＵＫＡ`` / ``ASUKA``) 是同一个写法; 大小写不同 (``AIKA`` / ``Aika``) 仍不认
    if by_key and not has_han_or_kana(name) and len(twins := await _width_twins(session, name)) == 1:
        actor = await session.get(Actor, next(iter(twins)))
        if actor is not None:
            return actor
    # 歧义或无命中: 以该名字本身新建展示名实体
    if not create:
        return None
    actor = Actor(name=name)
    session.add(actor)
    await session.flush()
    return actor


async def generic_witness(
    session: AsyncSession, name: str, candidates: Collection[str], taken: Collection[str] = ()
) -> str | None:
    """(fork) 共用署名的佐证: ``name`` 指向不止一位演员 (除展示名实体外至少有两位演员当别名, 与 ``actor_stage_name.alias_is_shared`` 同口径;
    或是一位演员的展示名、另有演员当别名) 时, ``candidates`` (同片网上来源名单里的别的名字) 里恰有一位演员 (按展示名或别名认)
    把 ``name`` 当别名, 就返回她的展示名; 否则 ``None``. 只写名不写姓的官方署名 (``ゆり``) 说明不了是谁, 别的站同一部片写的全名
    (``紗々原ゆり``) 能; 同一个写法分属两条演员时, 同片别的站写的那一位的名字同样能. ``taken`` 是这部片名单里别的署名:
    展示名就是其中之一的演员已经另有署名, 不拿来当佐证."""
    owners = {int(i) for i in (await session.exec(select(ActorAlias.actor_id).where(ActorAlias.name == name))).all()}
    display = (await session.exec(select(Actor.id).where(Actor.name == name))).first()
    others = owners - {display}
    if len(others) < (1 if display is not None else 2):
        return None
    credited = sorted({t for t in taken if t and t != name})
    elsewhere = (
        {int(i) for i in (await session.exec(select(Actor.id).where(col(Actor.name).in_(credited)))).all() if i}
        if credited
        else set()
    )
    found = (await _actor_ids_holding(session, [c for c in candidates if c != name]) & others) - elsewhere
    actor = await session.get(Actor, next(iter(found))) if len(found) == 1 else None
    return actor.name if actor is not None else None


async def _sole_display_holder(session: AsyncSession, co_names: Collection[str], existing: Actor) -> Actor | None:
    """(fork) 展示名是括号写法之一的另一位演员, 恰好一位时返回她."""
    found = (
        await session.exec(
            select(Actor).where(col(Actor.name).in_(sorted(set(co_names))), col(Actor.id) != existing.id)
        )
    ).all()
    return found[0] if len(found) == 1 else None


async def _width_twins(session: AsyncSession, name: str) -> set[int]:
    """(fork) 展示名或别名与 ``name`` 只差全角 / 半角 (NFKC 后相同, 大小写照算) 的演员 id."""
    width = unicodedata.normalize("NFKC", name)
    key = compute_match_key(name)
    if not key:
        return set()
    by_name = (await session.exec(select(Actor.id, Actor.name).where(Actor.match_key == key))).all()
    by_alias = (
        await session.exec(select(ActorAlias.actor_id, ActorAlias.name).where(ActorAlias.match_key == key))
    ).all()
    return {int(i) for i, n in [*by_name, *by_alias] if i is not None and unicodedata.normalize("NFKC", n) == width}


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
