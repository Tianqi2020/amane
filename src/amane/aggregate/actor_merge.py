"""演员名单的多源合成 (台账 Q69).

名单按「站点组」投票: 同一组的来源共用数据 (dmm 与 r18dev 的数据都来自 DMM; 同站点不同语言节点是同一个站), 只算一票.
规则见 ``merge_actor_lists``; 本模块不碰数据库, 演员库的别名与性别经 ``ActorEntity`` 传入.
"""

import unicodedata
from collections.abc import Callable, Collection, Mapping, Sequence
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
    """来源键 (``site`` 或 ``site:lang``) 所在的站点组: dmm 与 r18dev 数据同源合成一组, 其余按站点名, 各语言节点同组."""
    base = key.split(":", 1)[0]
    return _SITE_GROUPS.get(base, base)


def is_capped_javlibrary(key: str, actors: Sequence[object]) -> bool:
    """来源是 javlibrary 且名单恰为它每部的展示上限 (10 人): 名单可能被站点截断, 不能单独定名单."""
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
    warnings: list[str] = field(default_factory=list)
    """合并时遇到分不清的情形 (如平票分不出谁是改名), 不猜而记下的提示."""


@dataclass
class _Context:
    """合成过程里共用的只读材料: 各来源名单、同一人判断、性别表与主选名单 (资格判定一律以主选名单为准)."""

    sources: Sequence[tuple[str, Sequence[FilmActor]]]
    matcher: _Matcher
    genders: _Genders
    primary: Sequence[FilmActor]

    def eligible(self, actors: Sequence[FilmActor]) -> bool:
        """名单与主选名单至少一人相同. 不用扩张后的当前名单: 资格不能靠已补入的人一路传递."""
        return _shares_person(self.matcher, self.primary, actors)

    def keys_containing(self, names: Sequence[str], *, excluding: str) -> set[str]:
        """除 ``excluding`` 组外, 名单有资格且包含全部 ``names`` 的来源键 (佐证站)."""
        found: set[str] = set()
        for key, actors in self.sources:
            if site_group(key) == excluding or not self.eligible(actors):
                continue
            if all(_find(self.matcher, FilmActor(name=n), actors) is not None for n in names):
                found.add(key)
        return found

    def is_male(self, actor: FilmActor) -> bool:
        return self.genders.of(actor.name) == ActorGender.MALE


def _extend_to_superset(
    ctx: _Context, current: list[FilmActor], source: str, support: dict[str, set[str]]
) -> tuple[str, dict[str, set[str]]]:
    """超集步骤 (规则 3): 返回最后补人的来源, 并把补入者的来源写进 ``support``."""
    matcher = ctx.matcher
    while True:
        for key, actors in ctx.sources:
            group = site_group(key)
            if group == site_group(source) or not ctx.eligible(actors):
                continue
            # 当前名单里已知男优不要求在候选里找到.
            if any(_find(matcher, item, actors) is None for item in current if not ctx.is_male(item)):
                continue
            matched = {_find(matcher, item, actors) for item in current}
            extras = [item for i, item in enumerate(actors) if i not in matched and item.name and not ctx.is_male(item)]
            if not extras:
                continue
            large = len(extras) > ACTOR_LARGE_EXTRA_COUNT or len(extras) > ACTOR_LARGE_EXTRA_RATIO * len(current)
            unknown = any(ctx.genders.of(item.name) == ActorGender.UNKNOWN for item in extras)
            backing: set[str] = set()
            if large or unknown:
                backing = ctx.keys_containing([item.name for item in extras], excluding=group)
                if not backing:
                    continue
            current.extend(item.model_copy() for item in extras)
            source = key
            for item in extras:
                support.setdefault(item.name, set()).update({key, *backing})
            break
        else:
            return source, support


def _pick_renamed(
    ctx: _Context,
    group: str,
    extras: Sequence[tuple[FilmActor, set[str]]],
    backing: Callable[[FilmActor], int],
    unmatched: Sequence[FilmActor],
    warnings: list[str],
) -> set[int]:
    """从该组的多出者里挑出与没对上的当前名单人 (``unmatched``) 一一对应的改名者, 返回下标集合.

    先取被别的组佐证最少的; 平票时看有没有任何来源 (不限组) 同时列出「没对上的人」和候选人 ——
    同时出现过就不可能是改名, 排除; 仍分不出谁是改名就整批平票者都不投票并记一条 warning (不猜).
    """
    k = len(unmatched)
    if k >= len(extras):
        return set(range(len(extras)))
    if k == 0:
        return set()
    ranked = sorted(range(len(extras)), key=lambda i: (backing(extras[i][0]), i))
    cutoff = backing(extras[ranked[k - 1]][0])
    sure = [i for i in ranked if backing(extras[i][0]) < cutoff]
    tie = [i for i in ranked if backing(extras[i][0]) == cutoff]
    need = k - len(sure)
    if need == len(tie):
        return {*sure, *tie}

    def listed_together(item: FilmActor) -> bool:
        return any(
            _find(ctx.matcher, item, actors) is not None
            and any(_find(ctx.matcher, other, actors) is not None for other in unmatched)
            for _, actors in ctx.sources
        )

    candidates = [i for i in tie if not listed_together(extras[i][0])]
    if len(candidates) == need:
        return {*sure, *candidates}
    names = "、".join(extras[i][0].name for i in tie)
    lost = "、".join(item.name for item in unmatched)
    warnings.append(f"演员合并: {group} 多出 {names} 与未对上的 {lost} 分不清哪个是改名, 这些人都没有补入")
    return {*sure, *tie}


def _cross_validate(ctx: _Context, current: list[FilmActor], support: dict[str, set[str]], warnings: list[str]) -> None:
    """交叉验证步骤 (规则 4): 把被至少两个有资格的站点组独立给出的、当前名单之外的人补进 ``current``."""
    matcher = ctx.matcher
    per_group: dict[str, list[tuple[str, FilmActor]]] = {}
    for key, actors in ctx.sources:
        if ctx.eligible(actors):
            per_group.setdefault(site_group(key), []).extend((key, item) for item in actors)
    # 各组名单里不在当前名单的人 (按同一人去重, ``C`` 与 ``C（D）`` 算一个), 保持该组名单里的顺序.
    group_extras: dict[str, list[tuple[FilmActor, set[str]]]] = {}
    for group, entries in per_group.items():
        extras: list[tuple[FilmActor, set[str]]] = []
        for key, item in entries:
            if not item.name or ctx.is_male(item) or _find(matcher, item, current) is not None:
                continue
            for known, keys in extras:
                if matcher.same(known.name, item.name):
                    keys.add(key)
                    break
            else:
                extras.append((item, {key}))
        group_extras[group] = extras

    def backing(item: FilmActor) -> int:
        return sum(
            1 for extras in group_extras.values() if any(matcher.same(item.name, other.name) for other, _ in extras)
        )

    pending: list[tuple[FilmActor, set[str], set[str]]] = []  # 人, 站点组, 来源键
    for group, entries in per_group.items():
        group_actors = [item for _, item in entries]
        # 与没对上的当前名单人数一一对应的部分视为改名 / 别名差异, 只让多出的部分投票.
        unmatched = [item for item in current if not ctx.is_male(item) and _find(matcher, item, group_actors) is None]
        renamed = _pick_renamed(ctx, group, group_extras[group], backing, unmatched, warnings)
        for i, (item, keys) in enumerate(group_extras[group]):
            if i in renamed:
                continue
            for known, groups, known_keys in pending:
                if matcher.same(known.name, item.name):
                    groups.add(group)
                    known_keys.update(keys)
                    break
            else:
                pending.append((item, {group}, set(keys)))
    for item, groups, keys in pending:
        if len(groups) >= ACTOR_MIN_INDEPENDENT_SOURCES:
            current.append(item.model_copy())
            support.setdefault(item.name, set()).update(keys)


def merge_actor_lists(
    sources: Sequence[tuple[str, Sequence[FilmActor]]], identity: Mapping[str, ActorEntity] | None = None
) -> ActorMerge:
    """按链序给出的各来源演员名单 (非空) 合成最终名单. 规则按顺序:

    1. 主选: 链上第一个非空来源. javlibrary 每部最多只列 10 人, 恰为 10 人时不单独定名单, 链上有别的来源给出演员就以别的为准.
    2. 有资格的来源: 名单与主选名单至少一人相同; 零交集的当误配, 既不投票也不能当超集 (资格只看主选名单, 不随补入传递).
    3. 超集 (``_extend_to_superset``): 别的站点组 (不同于当前名单来源所在的组) 的名单把当前名单 (已知男优不计)
       整个包含且多出非男优时, 改用它, 取链上优先级最高的, 迭代到不能再扩. 多出的人里有性别未知的,
       或多出的人超过 3 个 / 超过原名单 2 倍时, 要另一个站点组也包含这些人才换. 来源记为最后补人的那个.
    4. 交叉验证 (``_cross_validate``): 在当前名单之外的人, 被至少两个有资格的站点组给出才补入 (只在一个组出现的不采用).
       每个组里先排除与「没对上的当前名单人数」一一对应的改名 / 别名差异 (取被别的组佐证最少的, 同样多取该组名单靠前的),
       只让多出的部分投票;
       ``C`` 与 ``C（D）`` 算同一人.
    5. 男优 (任一来源或演员库标男) 不因 3、4 补入; 性别未知的人补入前同样要两个站点组.
    6. 顺序: 主选来源的顺序在前, 补进的人按来源链序接在后面.

       平票时看有没有任何来源同时列出「没对上的人」和候选人, 同时出现即非改名; 仍分不出就都不补入并记 warning.

    名字是否同一人按名字写法加演员库别名表判断 (``_Matcher``). ``added_by`` 记补入者的来源键 (超集来源、
    投票的各组来源), 佐证站一并在内.
    """
    if not sources:
        raise ValueError("no actor sources")
    matcher = _Matcher(identity or {})
    primary_key, primary_list = next(
        ((key, actors) for key, actors in sources if not is_capped_javlibrary(key, actors)), sources[0]
    )
    ctx = _Context(sources, matcher, _Genders(sources, matcher), primary_list)
    current = [item.model_copy() for item in primary_list]
    support: dict[str, set[str]] = {}
    warnings: list[str] = []
    source, _ = _extend_to_superset(ctx, current, primary_key, support)
    _cross_validate(ctx, current, support, warnings)
    # 佐证站: 同样列了补入者的其他来源也记进去 (超集来源之外的站点).
    for name, keys in support.items():
        person = FilmActor(name=name)
        keys.update(key for key, actors in sources if _find(matcher, person, actors) is not None)
    return ActorMerge(
        source=source,
        actors=current,
        primary_source=primary_key,
        primary_actors=[item.model_copy() for item in primary_list],
        added_by={name: sorted(keys) for name, keys in support.items()},
        warnings=warnings,
    )


def lists_overlap(a: Sequence[str], b: Sequence[str]) -> bool:
    """两份名单 (名字) 是否至少有一人相同 (名字写法与括号别名, 不含演员库别名表)."""
    matcher = _Matcher({})
    return any(matcher.same(x, y) for x in a for y in b)


# 会列全演员的来源 (站点组): javlibrary (不满十人时)、dmm 与 r18dev. 官网、mgstage 一类只列主演的站不能单独证明「某人不在名单里」.
_COMPLETE_GROUPS = frozenset({"javlibrary", "dmm"})
# 演员资料里有这些站的快照, 说明该站按女优收录过此人: 一票否决「推断为男」.
FEMALE_ONLY_ACTOR_SITES = frozenset({"minnano", "gfriends"})


def _raw_items(snapshot: object) -> list[tuple[str, ActorGender]]:
    items = snapshot.get("actors") if isinstance(snapshot, Mapping) else None
    out: list[tuple[str, ActorGender]] = []
    for item in items if isinstance(items, list) else []:
        name = item.get("name") if isinstance(item, Mapping) else None
        if not isinstance(name, str) or not name:
            continue
        try:
            gender = ActorGender(item.get("gender") or ActorGender.UNKNOWN)
        except ValueError:
            gender = ActorGender.UNKNOWN
        out.append((name, gender))
    return out


def raw_actor_names(raw: Mapping[str, object]) -> set[str]:
    """各来源快照里列出的全部演员名 (含标男的), 供调用方一次查出演员库实体."""
    return {
        name for key, snapshot in raw.items() if key.split(":", 1)[0] != "local_nfo" for name, _ in _raw_items(snapshot)
    }


def infer_unlisted_males(
    actors: Sequence[str],
    raw: Mapping[str, object],
    known: Mapping[str, ActorGender],
    identity: Mapping[str, ActorEntity] | None = None,
    exempt: Collection[str] = (),
) -> set[str]:
    """影片名单里被判为男优的人 (NFO 与路径模板的「只收女演员」用), 只作写出判断, 不写回演员库.

    1. 来源标男: 任一非旧 NFO 来源把此人标成男, 且演员库没有把此人记为女 (``known`` / ``identity``), 直接算男.
    2. 名单外推断: 只在性别未知、且没有任何女优证据的人身上做. 须同时满足:
       - 有会列全演员的来源 (javlibrary 不满十人时, 或 dmm / r18dev; dmm 与 r18dev 算一组) 给出非空名单,
         名单里标男的条目不计入;
       - 这些名单与被十人上限截断的 javlibrary 名单里的人都能在影片名单里对上 (对上用 ``identity`` 的实体 id 加名字写法,
         别名、全半角、新旧艺名都算同一人); 对不上多半是改名, 整部不推断;
       - 此人不在任何来源 (含官网、mgstage、截断名单) 列出的非男名单里.
    一票否决 (不推断): 名字对到演员库的女性实体, 或 ``exempt`` 里有同一人 (调用方给出的: 实体有三围 / 罩杯资料、
    有只收女优站的快照, 或演员资料还没抓过, 此时性别没有依据, 先照写). 对到多个实体而分不清的名字也不推断.
    同一人按 ``identity`` 的实体 id 集合与名字写法判断; 调用方只应传入本片名单与本片各站名单里的名字.
    """
    ident = identity or {}
    matcher = _Matcher(ident)
    pieces_of = matcher.keys

    out: set[str] = set()
    male_keys: set[str] = set()
    complete: dict[str, list[frozenset[str]]] = {}
    capped: list[frozenset[str]] = []
    listed: list[frozenset[str]] = []
    for key, snapshot in raw.items():
        if key.split(":", 1)[0] == "local_nfo":
            continue
        items = _raw_items(snapshot)
        for name, gender in items:
            if gender == ActorGender.MALE:
                male_keys |= pieces_of(name)
        females = [pieces_of(name) for name, gender in items if gender != ActorGender.MALE]
        listed.extend(females)
        group = site_group(key)
        if is_capped_javlibrary(key, items):
            capped.extend(females)
        elif group in _COMPLETE_GROUPS and females:
            complete.setdefault(group, []).extend(females)

    veto_keys: set[str] = set()
    for name in (
        *exempt,
        *(name for name in actors if known.get(name) is ActorGender.FEMALE),
        *(name for name, entity in ident.items() if entity.gender == ActorGender.FEMALE),
    ):
        veto_keys |= pieces_of(name)

    def vetoed(name: str) -> bool:
        entity = ident.get(name)
        if entity is not None and not entity.ids and entity.gender != ActorGender.MALE:
            return True  # 对到多个实体, 分不清
        return bool(pieces_of(name) & veto_keys)

    for name in actors:
        if known.get(name, ActorGender.UNKNOWN) is ActorGender.MALE:
            continue
        if male_keys & pieces_of(name) and not vetoed(name):
            out.add(name)

    if not complete:
        return out
    mine = {name: pieces_of(name) for name in actors}
    everyone = set().union(*mine.values()) if mine else set()
    # 完整名单与截断名单里有人在影片名单里对不上: 多半是改名, 分不清谁是改名, 整部不推断.
    if any(not (keys & everyone) for keys in [k for groups in complete.values() for k in groups] + capped):
        return out
    online = [k for groups in complete.values() for k in groups]
    for name, keys in mine.items():
        if name in out or known.get(name, ActorGender.UNKNOWN) is not ActorGender.UNKNOWN or not keys:
            continue
        if vetoed(name) or any(keys & other for other in (*online, *capped, *listed)):
            continue
        out.add(name)
    return out
