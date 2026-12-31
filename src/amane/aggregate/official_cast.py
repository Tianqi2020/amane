"""官方出演名单的两种用法 (纯函数, 无 I/O).

1. **影片演员名单对官方名单** (``reconcile_official_cast``): 合并后的名单与官方来源 (``OFFICIAL_ACTOR_SITES``, DMM 的 ``ppvContent.actresses``
   带女优编号) 的出演者栏比对. 官方列了而名单里漏的补上; 名单里有、官方没有的, 只有被至少 ``min_groups`` 个非官方的独立来源组列出才保留
   (旧 NFO 不算独立来源), 否则去掉. 官方页没有出演者栏 (没有官方名单, 或与现名单零交集 = 误配) 的影片照旧按多来源, 不动.
2. **展示名统一成官方现名** (``decide_official_name``): 演员出演的影片里, 官方名单去掉演员自己与同片别的演员之后恰好剩一个名字 (位置上就是她),
   而她自己的名字不在官方名单里: 官方署名就是她的现名. 影片侧作品证据, 不靠名字相似; 各片一致才改. 例外: 与现名比对键相同的写法
   (``match_key`` 折叠简繁与异体: 叶月甲 / 葉月甲) 是 JavLibrary 简体页转换出来的错写, 一部片即改.
   (fork) 官方署名 ``名（别名、…）`` 按 ``split_actor_aliases`` 拆开: 括号外或括号里任一写法是她自己, 这部片就已经写着她 (不投票);
   投票、比对与改成的名字只用括号外的名字, 展示名不会变成带括号的整串. 只写名 (``given_name``) 又没有女优编号的官方署名不投票.

(fork) 第 1 条的例外: 官方名单与现名单各恰好剩一人没对上, 两个写法经演员库连得上 (``actor_merge.library_linked``: 一方是同名异人,
命中的实体里有另一方的实体) 时, 是同一个位置上的同一人只是写法不同 (另一个艺名 / 同读异字), 用官方写法顶替这个位置, 不补也不按来源组去留.
"""

from __future__ import annotations

from collections.abc import Callable, Collection, Iterable, Mapping, Sequence
from dataclasses import dataclass, field

from ..crawlers.models import FilmActor
from ..enums import ActorGender
from ..parsing.actor_name import split_actor_aliases
from ..utils.name_key import match_key
from .actor_dup import is_short_kana
from .actor_merge import (
    NON_ACTOR_VOTER_SITES,
    NON_INDEPENDENT_SITES,
    OFFICIAL_ACTOR_SITES,
    ActorEntity,
    corroborate_only,
    gender_key,
    name_matcher,
    site_group,
)
from .given_name import is_given_name

__all__ = [
    "SHORT_NAME_HELD_WARNING",
    "FilmOfficialView",
    "HeldName",
    "OfficialCastResult",
    "OfficialName",
    "decide_official_name",
    "hold_single_site_short_names",
    "reconcile_official_cast",
]


SHORT_NAME_HELD_WARNING = "short_name_held"
"""写进演员合并警告 (``short_name_held:<名字>``): 只有一个站点组列出的短名, 没有取用, 交人工 (用户 12-18「短名单站进待审」); 同时每个被拿掉的名字
由引擎记一条待审共演 (``HeldName``), 名字不会悄悄消失."""


@dataclass(frozen=True)
class HeldName:
    """被拿掉、交人工的单站短名."""

    name: str
    written: dict[str, str]
    """来源键 -> 该来源里的写法 (按来源顺序)."""
    groups: tuple[str, ...]
    """给出它的站点组 (只有一个)."""
    ambiguous: bool = False
    """名字在演员库里命中多个互不相干的实体 (同名异人)."""


def hold_single_site_short_names(
    sources: Sequence[tuple[str, Sequence[FilmActor]]],
    identity: Mapping[str, ActorEntity],
    keep: Collection[str] = (),
) -> tuple[list[tuple[str, list[FilmActor]]], list[HeldName]]:
    """只有一个站点组列出的短名 (``is_short_kana``: 只有名没有姓、不超过 3 字的假名) 不取用, 交人工; 官方来源也一样 (用户 12-18「短名单站进待审」).

    例外 (取用): 演员库里这个名字唯一对应一个实体、有资料且在库里出演不少于 ``ESTABLISHED_MIN_FILMS`` 部 (``ActorEntity.established``, 与共演判定同一口径,
    名字再短也不会是同名的另一个人); 别的独立站点组 (旧 NFO 不算, 同源的 dmm / r18dev 算一组) 也列了它; 用户采纳过的共演 (``keep``);
    没有别的独立来源有名单 (没有可对照的, 全拿掉名单会空; 佐证站 ``corroborate_only`` 的名单不当主选, 不算有对照, 但它列了同一个短名仍算).
    库里命中多人的短名 (``ActorEntity.ambiguous``) 与只是资料不足的短名处理相同, 只是 ``HeldName.ambiguous`` 记下原因.
    被拿掉的名字返回给调用方记待审并留警告."""
    kept_keys = {gender_key(name) for name in keep}
    matcher = name_matcher(
        identity
    )  # 别处列的同一人: 括号别名 (``名（别名）``) 与演员库别名 / 实体 id 都算, 不只比完全相同的写法
    out: list[tuple[str, list[FilmActor]]] = []
    held: dict[str, HeldName] = {}
    for key, actors in sources:
        group = site_group(key)
        if key.split(":", 1)[0] in NON_INDEPENDENT_SITES:
            out.append((key, list(actors)))
            continue
        others = [
            (k, a)
            for k, a in sources
            if site_group(k) != group and k.split(":", 1)[0] not in NON_INDEPENDENT_SITES and a
        ]
        if not any(not corroborate_only(k) for k, _ in others):  # (fork) 清单 A-39
            out.append((key, list(actors)))
            continue
        elsewhere = [item for _, a in others for item in a]
        kept: list[FilmActor] = []
        for item in actors:
            entity = identity.get(item.name)
            if (
                is_short_kana(item.name)
                and not (entity is not None and entity.established)
                and not any(matcher.same(item.name, other.name) for other in elsewhere)
                and gender_key(item.name) not in kept_keys
            ):
                prior = held.get(item.name)
                written = {**(prior.written if prior else {}), key: item.name}
                held[item.name] = HeldName(item.name, written, (group,), bool(entity is not None and entity.ambiguous))
                continue
            kept.append(item)
        if kept:
            out.append((key, kept))
    return out, list(held.values())


@dataclass
class OfficialCastResult:
    actors: list[FilmActor]
    added: dict[str, str] = field(default_factory=dict)
    """补入的名字 -> 给出它的官方来源键."""
    removed: dict[str, str] = field(default_factory=dict)
    """去掉的名字 -> 原因."""
    applied: bool = False
    """是否有官方名单参与 (没有就原样返回)."""
    renamed: dict[str, tuple[str, str]] = field(default_factory=dict)
    """(fork) 用官方写法顶替的名字 -> (官方写法, 给出它的官方来源键), 见模块说明."""


def _is_official(key: str) -> bool:
    return key.split(":", 1)[0] in OFFICIAL_ACTOR_SITES


def reconcile_official_cast(
    merged: Sequence[FilmActor],
    sources: Sequence[tuple[str, Sequence[FilmActor]]],
    *,
    same: Callable[[str, str], bool],
    min_groups: int = 3,
    keep: Collection[str] = (),
    linked: Callable[[str, str], bool] | None = None,  # (fork)
) -> OfficialCastResult:
    """规则见模块说明. ``sources`` 是各来源的名单 (已去男演员, 来源键 ``站`` 或 ``站:语言``).

    ``keep`` 是用户采纳过的共演 (``approved_costars``): 不管官方名单有没有、来源组够不够, 一律保留, 不删.
    ``linked`` (fork): 两个写法经演员库连得上 (``actor_merge.library_linked``); 不给就不做顶替."""
    official = [
        (key, [a for a in actors if a.gender is not ActorGender.MALE])
        for key, actors in sources
        if _is_official(key) and actors
    ]
    # 有资格的官方名单: 与现名单至少一人相同 (零交集当误配)
    official = [(key, actors) for key, actors in official if any(same(a.name, m.name) for a in actors for m in merged)]
    if not official:
        return OfficialCastResult(list(merged))
    result = OfficialCastResult([], applied=True)
    official_names: list[FilmActor] = []
    for key, actors in official:
        for item in actors:
            if not any(same(item.name, seen.name) for seen in official_names):
                official_names.append(item)
                if not any(same(item.name, m.name) for m in merged):
                    result.added[item.name] = key
    official_groups = {site_group(key) for key, _ in official}
    swap = _same_slot(merged, official_names, result.added, same=same, keep=keep, linked=linked)  # (fork)
    for item in merged:
        if swap is not None and item.name == swap.name:  # (fork)
            result.actors.append(official_item := swap.official.model_copy())
            result.renamed[item.name] = (official_item.name, result.added.pop(official_item.name))
            continue
        if (
            item.gender is ActorGender.MALE
            or any(same(item.name, o.name) for o in official_names)
            or any(same(item.name, kept) for kept in keep)
        ):
            result.actors.append(item)
            continue
        groups = {
            site_group(key)
            for key, actors in sources
            if not _is_official(key)
            and site_group(key) not in NON_ACTOR_VOTER_SITES
            and site_group(key) not in official_groups
            and any(same(item.name, a.name) for a in actors)
        }
        if len(groups) >= min_groups:
            result.actors.append(item)
        else:
            result.removed[item.name] = (
                f"官方出演者栏没有, 只有 {len(groups)} 个非官方独立来源组列出 (不足 {min_groups})"
            )
    # 官方列了而名单漏的: 按官方顺序接在后面 (带女优编号)
    for item in official_names:
        if item.name in result.added:
            result.actors.append(item.model_copy())
    return result


@dataclass(frozen=True)
class _Swap:
    name: str
    official: FilmActor


def _same_slot(
    merged: Sequence[FilmActor],
    official_names: Sequence[FilmActor],
    added: Mapping[str, str],
    *,
    same: Callable[[str, str], bool],
    keep: Collection[str],
    linked: Callable[[str, str], bool] | None,
) -> _Swap | None:
    """(fork) 官方与现名单各恰好剩一人没对上、两个写法经演员库连得上: 现名单里那一位与官方写法 (见模块说明); 否则 ``None``."""
    if linked is None or len(added) != 1:
        return None
    left = [
        item
        for item in merged
        if item.gender is not ActorGender.MALE
        and not any(same(item.name, o.name) for o in official_names)
        and not any(same(item.name, kept) for kept in keep)
    ]
    official = next(o for o in official_names if o.name in added)
    if len(left) != 1 or not linked(left[0].name, official.name):
        return None
    return _Swap(left[0].name, official)


@dataclass(frozen=True)
class FilmOfficialView:
    """演员的一部影片: 官方名单 ``(名字, 女优编号)`` 与同片别的演员的名字 (展示名与别名)."""

    number: str
    official: tuple[tuple[str, str | None], ...]
    others: frozenset[str] = frozenset()
    web_names: frozenset[str] = frozenset()
    """网上非官方来源 (不含旧 NFO) 的名单里, 去掉演员自己与同片别的演员之后剩下的名字: 官方署名若也在这里, 就有独立来源作证."""


@dataclass(frozen=True)
class OfficialName:
    name: str
    person_id: str | None
    films: tuple[str, ...]
    basis: str


def _credit(name: str) -> tuple[str, tuple[str, ...]]:
    """(fork) 官方署名拆成括号外的名字与括号里的写法; 拆不出名字的照原写法."""
    head, aliases = split_actor_aliases(name)
    return (head or name), tuple(aliases)


def decide_official_name(
    current: str,
    aliases: Collection[str],
    views: Iterable[FilmOfficialView],
    *,
    min_films: int = 2,
    known_ids: Collection[str] = (),
) -> OfficialName | None:
    """规则见模块说明. 返回要改成的官方现名; 不用改 / 证据不足 / 各片不一致返回 ``None``."""
    exact = {current, *aliases}
    votes: dict[str, list[tuple[str, str | None]]] = {}
    corroborated: set[str] = set()
    for view in views:
        credits = [(_credit(n), pid) for n, pid in view.official if n]
        if any(name in exact for (head, olds), _ in credits for name in (head, *olds)):
            continue  # 官方名单里已经是她自己 (现名或别名, 含括号里的写法): 这部片说明不了改名
        others = {match_key(o) for o in view.others}
        left = [
            (head, pid) for (head, olds), pid in credits if not {match_key(name) for name in (head, *olds)} & others
        ]
        if len(left) == 1:
            if left[0][1] is None and is_given_name(left[0][0]):
                continue  # (fork) 只写名、又没有女优编号的官方署名 (素人系列的化名) 说明不了她的现名
            votes.setdefault(left[0][0], []).append((view.number, left[0][1]))
            if any(match_key(left[0][0]) == match_key(_credit(w)[0]) for w in view.web_names):
                corroborated.add(left[0][0])
    if len(votes) != 1:
        return None
    name, entries = next(iter(votes.items()))
    if match_key(name) == match_key(current) and name != current:
        return OfficialName(name, entries[0][1], tuple(n for n, _ in entries), "spelling_variant")
    ids = {pid for _, pid in entries if pid}
    if len(entries) < min_films and name not in corroborated and not (ids & set(known_ids)):
        return None  # 只有一部片、又没有独立来源或已知女优编号作证: 不改 (可能只是名单里漏了别的人)
    basis = (
        "dmm_actress_id"
        if ids & set(known_ids)
        else "official_cast_corroborated"
        if name in corroborated
        else "official_cast_position"
    )
    return OfficialName(name, next(iter(ids), None), tuple(n for n, _ in entries), basis)
