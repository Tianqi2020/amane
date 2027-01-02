"""名字→演员的唯一解析入口 (``resolve_actor_by_name``).

展示名精确命中优先; 否则别名唯命中; 再否则 (仅刮削路径、名字含汉字或假名) 展示名或别名的比对键唯命中
(只命中展示名、且有多个同键重复实体时取影片最多的); 歧义或无命中时以该名字本身 get-or-create
展示名实体, 禁止归给任一共享候选. block 判定不在此层, 由调用方在解析前后各查一次.
"""

from __future__ import annotations

import unicodedata
from collections.abc import Collection, Mapping
from datetime import date
from typing import TYPE_CHECKING

from sqlalchemy import event
from sqlalchemy.orm import Mapper, Session, SessionTransaction, object_session
from sqlmodel import col, func, select
from sqlmodel.ext.asyncio.session import AsyncSession

from ..aggregate.actor_dup import normalize_provider_ids
from ..aggregate.actor_identity import fold_number
from ..aggregate.name_strength import is_weak_name
from ..enums import ActorField, ActorGender
from ..parsing.actor_name import year_marked_base  # (fork)
from ..utils.jp_variants import MAX_VARIANTS_PER_ACTOR, old_form_variants, standard_variants
from ..utils.name_key import has_han_or_kana
from ..utils.name_key import match_key as compute_match_key
from .actor_person import locked_fields_of
from .models import Actor, ActorAlias, ActorIdentityRecord, ActorSiteId, MetadataActor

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

#: (fork, Q601) 写会话 ``info`` 里「这部片的网上出演名单这次多出来的名字」(影片 id -> 名字集合); 提交前钩子据此给名字对得上、
#: 而那一页还只填空或身份没定的演员排同一种离线复核.
CAST_CREDITS_KEY = "identity_recheck_cast_credits"


@event.listens_for(Session, "after_soft_rollback")
def _forget_created_actors(session: Session, previous_transaction: SessionTransaction) -> None:
    """整个事务回滚后, 本事务里记下的新演员 id 作废 (行已不在, 不能入队); SAVEPOINT 的回滚不清, 外层事务仍有效."""
    if not previous_transaction.nested:
        session.info.pop(CREATED_ACTORS_KEY, None)
        session.info.pop(RELINK_NAMES_KEY, None)
        session.info.pop(IDENTITY_RECHECK_KEY, None)
        session.info.pop(CAST_CREDITS_KEY, None)


@event.listens_for(Session, "after_rollback")
def _forget_created_actors_on_db_rollback(session: Session) -> None:
    """真正的数据库回滚之后同样作废 (与 ``after_soft_rollback`` 互为保险)."""
    if session.in_nested_transaction():  # (fork) 退回保存点也派发这个事件, 外层事务仍有效
        return
    session.info.pop(CREATED_ACTORS_KEY, None)
    session.info.pop(RELINK_NAMES_KEY, None)
    session.info.pop(IDENTITY_RECHECK_KEY, None)
    session.info.pop(CAST_CREDITS_KEY, None)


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
    person_ids: Collection[str] = (),  # (fork)
) -> Actor | None:
    """空名返回 None. 歧义或无命中时以该名字新建展示名实体; ``create=False`` 时不建 (返回 ``None``).

    ``person_ids`` (fork): 这个署名带的官方女优编号; 只有一个、且库里恰有一位登记着它而署名写法 (含 ``co_names``) 是她的名字时归她
    (同名分人按编号认, 拆开后不再并回去).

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
    if len(set(person_ids)) == 1:  # (fork)
        known = await _person_id_holder(session, next(iter(person_ids)), {name, *co_names})
        if known is not None:
            return known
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
    # (fork) 拉丁字母名只差全角 / 半角 (``ＡＳＵＫＡ`` / ``ASUKA``) 是同一个写法; 大小写不同 (``AIKA`` / ``Aika``) 仍不认
    if by_key and not has_han_or_kana(name) and len(twins := await _width_twins(session, name)) == 1:
        actor = await session.get(Actor, next(iter(twins)))
        if actor is not None:
            return actor
    # 歧义或无命中: 以该名字本身新建展示名实体
    # (fork)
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


WEAK_ALIAS_MARGIN_DAYS = 365
"""影片早于她各页面最早作品超过这么多天, 只靠弱名别名的署名就不归她 (``weak_alias_unbacked``)."""


async def weak_alias_unbacked(
    session: AsyncSession,
    actor: Actor,
    name: str,
    number: str,
    release: str | None,
    co_names: Collection[str] = (),
) -> bool:
    """(fork, 用户 12-22) 署名只靠太短的别名 (``桃々`` ``えみ``, ``is_weak_name``) 归到她名下, 而她的页面都不支持这部片:
    没有一页列着它, 它又比每一页最早的作品早一年以上. 同名的人多, 这样的别名说明不了是她. 页面没有日期可比时返回 ``False``.

    (审查第 3 轮) 署名与展示名只差写法 (全半角等, 比对键相同) 不算别名; 用户锁了别名的不拆; ``co_names`` (同一个署名括号里、别的站写的别的写法)
    有一个就是她的名字时有佐证, 不拆 —— 写的是另一位时照样要看页面支不支持."""
    key_name = compute_match_key(name)
    if key_name == compute_match_key(actor.name) or not is_weak_name(name) or not release:
        return False
    if ActorField.ALIASES in locked_fields_of(actor):
        return False
    if co_keys := {compute_match_key(n) for n in co_names} - {key_name, ""}:
        mine = (await session.exec(select(ActorAlias.match_key).where(ActorAlias.actor_id == actor.id))).all()
        if co_keys & {compute_match_key(actor.name), *mine}:
            return False
    wrong = {
        site
        for site, status in (
            await session.exec(
                select(ActorIdentityRecord.site, ActorIdentityRecord.status).where(
                    ActorIdentityRecord.actor_id == actor.id
                )
            )
        ).all()
        if status in ("foreign", "suspect")
    }
    pages = [page for site, page in (actor.raw or {}).items() if isinstance(page, dict) and site not in wrong]
    key = fold_number(number)
    if any(fold_number(str(n)) == key for page in pages for n in page.get("film_numbers") or []):
        return False
    oldest = [str(day)[:10] for page in pages if (day := page.get("films_oldest"))]
    try:
        first = min(date.fromisoformat(day) for day in oldest)
        return (first - date.fromisoformat(release[:10])).days > WEAK_ALIAS_MARGIN_DAYS
    except ValueError:  # 没有日期 (空列表) 或日期不完整: 比不出来
        return False


async def generic_witness(
    session: AsyncSession, name: str, candidates: Collection[tuple[str, ...]], taken: Collection[str] = ()
) -> str | None:
    """(fork) 共用署名的佐证: ``name`` 指向不止一位演员 (除展示名实体外至少有两位演员当别名, 与 ``actor_stage_name.alias_is_shared`` 同口径;
    或是一位演员的展示名、另有演员当别名) 时, ``candidates`` (同片网上来源名单里的别的署名, 每个是括号内外的几个写法) 里恰有一位演员 (按展示名或别名认)
    把 ``name`` 当别名, 就返回她的展示名; 否则 ``None``. 只写名不写姓的官方署名 (``ゆり``) 说明不了是谁, 别的站同一部片写的全名
    (``紗々原ゆり``) 能; 同一个写法分属两条演员时, 同片别的站写的那一位的名字同样能. ``taken`` 是这部片名单里别的署名:
    展示名就是其中之一的演员已经另有署名, 不拿来当佐证.

    能当佐证的名字要能分出是谁: 与 ``name`` 只是写法不同 (比对键相同: 全角 / 半角、大小写、异体字, ``ＡＳＵＫＡ`` 之于 ``ASUKA``)
    的不算 (说的还是这个写法); 它本身也是展示名实体的写法、或同时是几位共用者的写法 (``香月みお`` 同是展示名实体与别名拥有者的别名) 的也不算.
    一个署名里的几个写法 (``Arisu（鈴木ありす）``) 是同一个人: 只认每个写法都指向的那位, 指向的人互相矛盾时整个署名不算."""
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
    key = compute_match_key(name)
    pool = others | ({display} if display is not None else set())
    found: set[int] = set()
    witnesses = [[s for s in credit if s != name and compute_match_key(s) != key] for credit in candidates]
    holding = await _actor_ids_holding_each(session, [s for credit in witnesses for s in credit])
    for credit in witnesses:
        known = [holding[s] for s in credit if s in holding]
        pointed = set.intersection(*known) & pool if known else set()
        if len(pointed) == 1 and pointed <= others:
            found |= pointed
    found -= elsewhere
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


async def _person_id_holder(session: AsyncSession, person_id: str, names: Collection[str]) -> Actor | None:
    """(fork) 登记着这个官方女优编号、且名字对得上的唯一一位."""
    found = (
        await session.exec(
            select(ActorSiteId.actor_id).where(
                col(ActorSiteId.site_person_id) == person_id, col(ActorSiteId.site).in_(["dmm", "r18dev"])
            )
        )
    ).all()
    ids = {int(i) for i in found}
    if len(ids) != 1 or not ids <= await _actor_ids_holding(session, names):
        return None
    return await session.get(Actor, next(iter(ids)))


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


async def _actor_ids_holding_each(session: AsyncSession, names: Collection[str]) -> dict[str, set[int]]:
    """(fork) 每个名字 -> 展示名或别名是它的演员 id (谁都没有的名字不出现)."""
    wanted = sorted({n for n in names if n})
    if not wanted:
        return {}
    out: dict[str, set[int]] = {}
    by_name = (await session.exec(select(Actor.name, Actor.id).where(col(Actor.name).in_(wanted)))).all()
    by_alias = (
        await session.exec(select(ActorAlias.name, ActorAlias.actor_id).where(col(ActorAlias.name).in_(wanted)))
    ).all()
    for holder_name, actor_id in [*by_name, *by_alias]:
        if actor_id is not None:
            out.setdefault(str(holder_name), set()).add(int(actor_id))
    return out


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


# (fork)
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
