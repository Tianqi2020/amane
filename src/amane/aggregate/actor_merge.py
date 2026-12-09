"""演员名单的多源合成 (台账 Q69).

名单按「站点组」投票: 同一组的来源共用数据 (dmm 与 r18dev 的数据都来自 DMM; 同站点不同语言节点是同一个站), 只算一票.
规则见 ``merge_actor_lists``; 本模块不碰数据库, 演员库的别名与性别经 ``ActorEntity`` 传入.
"""

import unicodedata
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field

from ..crawlers.models import FilmActor
from ..enums import ActorGender
from ..parsing.actor_name import normalize_actor_name, split_actor_aliases

# javlibrary 每部最多只列 10 位演员 (实测 DAZD-323 实际 53 人、KWBD-446 实际 64 人, 页面没有「更多」); 恰为这个数时名单可能被截断.
JAVLIBRARY_ACTOR_DISPLAY_CAP = 10
# 互不包含的名单里, 不在主名单的人至少要被这么多个站点组给出才补入.
ACTOR_MIN_INDEPENDENT_SOURCES = 2
# 超集多出的人超过这个数, 或超过原名单的 2 倍时, 要另一个站点组也包含这些人才换 (防单站误配成含本片主演的合集).
ACTOR_LARGE_EXTRA_COUNT = 3
ACTOR_LARGE_EXTRA_RATIO = 2

# 数据同源的站点: 这些站点合成一个站点组.
_SITE_GROUPS = {"dmm": "dmm", "r18dev": "dmm"}


@dataclass(frozen=True)
class ActorEntity:
    """演员库里按展示名或别名命中的实体. ``ids`` 为空表示没命中或命中多个实体 (歧义不猜); ``gender`` 取实体已知性别."""

    ids: frozenset[int] = frozenset()
    gender: ActorGender = ActorGender.UNKNOWN


def site_group(key: str) -> str:
    base = key.split(":", 1)[0]
    return _SITE_GROUPS.get(base, base)


def is_capped_javlibrary(key: str, actors: Sequence[object]) -> bool:
    return key.split(":", 1)[0] == "javlibrary" and len(actors) == JAVLIBRARY_ACTOR_DISPLAY_CAP


def gender_key(name: str) -> str:
    """名字比较键: 全半角与空格差异 (``成瀬 心美`` / ``成瀬心美``) 不当成两个人."""
    return "".join(unicodedata.normalize("NFKC", name).split()).casefold()


@dataclass
class _Matcher:
    identity: Mapping[str, ActorEntity]
    _keys: dict[str, frozenset[str]] = field(default_factory=dict)

    def pieces(self, name: str) -> list[str]:
        canonical, aliases = split_actor_aliases(normalize_actor_name(name))
        return [piece for piece in (name, canonical, *aliases) if piece]

    def keys(self, name: str) -> frozenset[str]:
        """一个名字的比较键: 名字写法 (规范名与括号别名) 加演员库实体 id (``#id``); 任一键相同即同一人."""
        cached = self._keys.get(name)
        if cached is None:
            found = {key for key in (gender_key(piece) for piece in self.pieces(name)) if key}
            for piece in self.pieces(name):
                entity = self.identity.get(piece)
                if entity is not None:
                    found.update(f"#{i}" for i in entity.ids)
            cached = self._keys[name] = frozenset(found)
        return cached

    def same(self, a: str, b: str) -> bool:
        return bool(self.keys(a) & self.keys(b))


class _Genders:
    """名字 → 已知性别: 跨所有来源与演员库建表, 任一处标男即按男; 没有男的标记时有女即女; 否则未知."""

    def __init__(self, sources: Sequence[tuple[str, Sequence[FilmActor]]], matcher: _Matcher) -> None:
        self._matcher = matcher
        self._seen: dict[str, set[ActorGender]] = {}
        for _, actors in sources:
            for item in actors:
                self._add(item.name, item.gender)
        for entity_name, entity in matcher.identity.items():
            self._add(entity_name, entity.gender)

    def _add(self, name: str, gender: ActorGender) -> None:
        if gender == ActorGender.UNKNOWN:
            return
        for key in self._matcher.keys(name):
            self._seen.setdefault(key, set()).add(gender)

    def of(self, name: str) -> ActorGender:
        genders: set[ActorGender] = set()
        for key in self._matcher.keys(name):
            genders |= self._seen.get(key, set())
        if ActorGender.MALE in genders:
            return ActorGender.MALE
        return ActorGender.FEMALE if ActorGender.FEMALE in genders else ActorGender.UNKNOWN


def _find(matcher: _Matcher, actor: FilmActor, among: Sequence[FilmActor]) -> int | None:
    return next((i for i, other in enumerate(among) if matcher.same(actor.name, other.name)), None)


def _shares_person(matcher: _Matcher, base: Sequence[FilmActor], other: Sequence[FilmActor]) -> bool:
    return any(_find(matcher, item, other) is not None for item in base)


@dataclass
class ActorMerge:
    source: str
    actors: list[FilmActor]
    primary_source: str
    primary_actors: list[FilmActor]
    added_by: dict[str, list[str]] = field(default_factory=dict)
    """补入的人 (展示名) → 给出他的来源 (排序后的来源键)."""


def merge_actor_lists(
    sources: Sequence[tuple[str, Sequence[FilmActor]]], identity: Mapping[str, ActorEntity] | None = None
) -> ActorMerge:
    """按链序给出的各来源演员名单 (非空) 合成最终名单. 规则按顺序:

    1. 主选: 链上第一个非空来源. javlibrary 每部最多只列 10 人, 恰为 10 人时不单独定名单, 链上有别的来源给出演员就以别的为准.
    2. 有资格的来源: 名单与当前名单至少一人相同; 零交集的当误配, 既不投票也不能当超集.
    3. 超集: 别的站点组 (不同于当前名单来源所在的组) 的名单把当前名单 (已知男优不计) 整个包含且多出非男优时, 改用它,
       取链上优先级最高的, 迭代到不能再扩. 多出的人里有性别未知的, 或多出的人超过 3 个 / 超过原名单 2 倍时,
       要另一个站点组也包含这些人才换. 来源记为最后补人的那个.
    4. 交叉验证: 在当前名单之外的人, 被至少两个有资格的站点组给出才补入 (只在一个组出现的不采用). 某个组多出的人数不超过
       它没对上的当前名单人数时, 视为改名 / 别名差异 (一一对应的换人), 该组不投票.
    5. 男优 (任一来源或演员库标男) 不因 3、4 补入; 性别未知的人补入前同样要两个站点组.
    6. 顺序: 主选来源的顺序在前, 补进的人按来源链序接在后面.

    名字是否同一人按名字写法加演员库别名表判断 (``_Matcher``).
    """
    if not sources:
        raise ValueError("no actor sources")
    matcher = _Matcher(identity or {})
    genders = _Genders(sources, matcher)
    primary_key, primary_list = next(
        ((key, actors) for key, actors in sources if not is_capped_javlibrary(key, actors)), sources[0]
    )
    current = [item.model_copy() for item in primary_list]
    source = primary_key
    support: dict[str, set[str]] = {}

    def groups_containing(names: Sequence[str], *, excluding: str) -> set[str]:
        """除 ``excluding`` 外, 名单有资格 (与当前名单有交集) 且包含全部 ``names`` 的站点组."""
        found: set[str] = set()
        for key, actors in sources:
            group = site_group(key)
            if group == excluding or not _shares_person(matcher, current, actors):
                continue
            if all(_find(matcher, FilmActor(name=n), actors) is not None for n in names):
                found.add(group)
        return found

    while True:
        for key, actors in sources:
            group = site_group(key)
            if group == site_group(source) or not _shares_person(matcher, current, actors):
                continue
            # 当前名单里已知男优不要求在候选里找到.
            if any(
                _find(matcher, item, actors) is None for item in current if genders.of(item.name) != ActorGender.MALE
            ):
                continue
            matched = {_find(matcher, item, actors) for item in current}
            extras = [
                item
                for i, item in enumerate(actors)
                if i not in matched and item.name and genders.of(item.name) != ActorGender.MALE
            ]
            if not extras:
                continue
            large = len(extras) > ACTOR_LARGE_EXTRA_COUNT or len(extras) > ACTOR_LARGE_EXTRA_RATIO * len(current)
            unknown = any(genders.of(item.name) == ActorGender.UNKNOWN for item in extras)
            if (large or unknown) and not groups_containing([item.name for item in extras], excluding=group):
                continue
            current.extend(item.model_copy() for item in extras)
            source = key
            for item in extras:
                support.setdefault(item.name, set()).add(key)
            break
        else:
            break

    # 交叉验证: 按站点组合并各组的名单 (同组各节点取并集), 统计当前名单之外的人.
    per_group: dict[str, list[tuple[str, FilmActor]]] = {}
    for key, actors in sources:
        if _shares_person(matcher, current, actors):
            per_group.setdefault(site_group(key), []).extend((key, item) for item in actors)
    pending: list[tuple[FilmActor, set[str], set[str]]] = []  # 人, 站点组, 来源键
    for group, entries in per_group.items():
        group_actors = [item for _, item in entries]
        missing = sum(
            1
            for item in current
            if genders.of(item.name) != ActorGender.MALE and _find(matcher, item, group_actors) is None
        )
        extras = [
            (key, item)
            for key, item in entries
            if item.name and _find(matcher, item, current) is None and genders.of(item.name) != ActorGender.MALE
        ]
        distinct = {matcher.keys(item.name) for _, item in extras}
        if len(distinct) <= missing:
            continue  # 一一对应的换人: 改名 / 别名差异
        for key, item in extras:
            for known, groups, keys in pending:
                if matcher.same(known.name, item.name):
                    groups.add(group)
                    keys.add(key)
                    break
            else:
                pending.append((item, {group}, {key}))
    for item, groups, keys in pending:
        if len(groups) >= ACTOR_MIN_INDEPENDENT_SOURCES:
            current.append(item.model_copy())
            support.setdefault(item.name, set()).update(keys)
    return ActorMerge(
        source=source,
        actors=current,
        primary_source=primary_key,
        primary_actors=[item.model_copy() for item in primary_list],
        added_by={name: sorted(keys) for name, keys in support.items()},
    )
