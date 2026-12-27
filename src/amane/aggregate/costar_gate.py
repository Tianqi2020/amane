"""(fork) 共演缺口 (``RescueTrigger.COSTAR_GAP``) 触发的第三段少走一次 (台账 Q212): 纯函数, 不读配置与数据库.

起因: 下架片只因「名单可能漏人」触发兜底, 却几乎没有收获 (12-15 的 118 部里 117 部走兜底, costar_gap 60 部, 一部没采纳), 每部多等一轮限速排队.
三处收窄, 设置 ``scraping.costar_gap_narrow`` 关闭即回到旧行为:

1. **官方名单齐全就不触发** (``official_cast_settled``): 前两段有官方来源 (DMM / 片商官网等, ``OFFICIAL_ACTOR_SITES``) 给了与当前名单有交集的名单,
   且每个列了名单的来源 (旧 NFO 不算) 的非男人数都与当前名单一致, 并且官方名单与至少一个非官方独立站点组人数和成员都一致 (``two_lists_agree``):
   只有官方一份名单时不算齐全 (官方没列某人不算反证), 另有一个独立站点组印证才不触发. 第三段站已有缓存快照时不受收窄限制 (``cached_full_cast``, 缓存优先, 不联网).
   官方名单只写名不写姓 (``given_name.given_only``) 时不算: 说明不了是谁, 全名要靠完整演员表的来源.
2. **只问能给完整演员表的站** (``COMPLETE_CAST_SITES``): 只因共演缺口触发时, 其余兜底站 (存档站本来就跳过; javtrailers / surugaya 的演员栏只是商品页上的摘录) 不请求.
3. **两站一致即停** (``batches`` + ``two_lists_agree``): 这些站按路由顺序每两个一批请求; 一批请求完后, 通过身份核对的结果里已有两个独立站点组给出一致的
   非男名单就不再请求后面的站.

另有 (不随设置关闭) **只写名的官方名单换全名** (``upgrade_given_cast``): 非男署名全是只写名的写法时, 两个独立站点组的完整演员表一致给出全名, 名单换成全名
(来源原样的写法, 不把原署名拼进括号: 带括号的整串会被当成展示名; 原署名留在官方来源的快照与日志里).

另一个缺口 (``weakly_supported``): 没有官方名单、有人只有一个站点组列了时, 同样请完整演员表的站核一次.

接入点: ``engine._costar_gap`` 与 ``engine._collect_rescue`` 标 ``(fork)`` 处.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import TYPE_CHECKING, Any

from ..enums import ActorGender
from .actor_merge import (
    ACTOR_MIN_INDEPENDENT_SOURCES,
    NON_INDEPENDENT_SITES,
    OFFICIAL_ACTOR_SITES,
    costar_matcher,
    site_group,
)
from .given_name import given_fits, given_only
from .identity import person_name_keys

if TYPE_CHECKING:
    from collections.abc import Sequence

    from ..crawlers.models import FilmActor
    from .actor_merge import ActorEntity

__all__ = [
    "COMPLETE_CAST_SITES",
    "COSTAR_AGREED",
    "COSTAR_ASKED_AT_ONCE",
    "NOT_FULL_CAST",
    "agreeing_lists",
    "batches",
    "official_cast_settled",
    "two_lists_agree",
    "unasked_cast_sites",
    "upgrade_given_cast",
    "weakly_supported",
]

COMPLETE_CAST_SITES: frozenset[str] = frozenset(
    {"sougouwiki_film", "avbase", "avwiki", "minnano_film", "avwiki_perfect"}
)
"""只因共演缺口触发时才请求的兜底站: 页面按作品列出完整的出演者名单 (与影片页一一对应), 不是商品页上截取的几个名字."""

COSTAR_ASKED_AT_ONCE = 2
"""每批同时请求几个站: 两个独立站点组一致就够了."""

COSTAR_AGREED = "costar_agreed"
"""报告 ``reason``: 前面请求的两个独立站已给出一致的名单, 后面的站没请求."""

NOT_FULL_CAST = "costar_not_full_cast"
"""报告 ``reason``: 只因共演缺口触发, 这个站给不出完整演员表, 没请求."""


def _non_male(actors: Sequence[FilmActor]) -> list[str]:
    return [item.name for item in actors if item.name and item.gender != ActorGender.MALE]


def official_cast_settled(
    front: Sequence[tuple[str, Sequence[FilmActor]]],
    current: Sequence[FilmActor],
    identity: Mapping[str, ActorEntity],
) -> bool:
    """官方来源名单齐全且被另一个独立站点组印证: 前两段有官方来源的名单与当前名单有交集, 每个列了名单的来源 (旧 NFO 不算) 非男人数都等于当前名单的,
    且官方名单与至少一个非官方站点组人数和成员都一致. 非男署名全是只写名的官方名单不算 (``given_only``)."""
    usable = [(key, actors) for key, actors in front if key.split(":", 1)[0] not in NON_INDEPENDENT_SITES]
    want = len(_non_male(current))
    if not want:
        return False
    matcher = costar_matcher(identity, [current, *(actors for _, actors in usable)])
    official = [
        actors
        for key, actors in usable
        if key.split(":", 1)[0] in OFFICIAL_ACTOR_SITES
        and not given_only(_non_male(actors))
        and any(matcher.same(a.name, b.name) for a in actors for b in current)
    ]
    if not official:
        return False
    if not all(len(_non_male(actors)) == want for _, actors in usable if _non_male(actors)):
        return False
    official_keys = [
        (key, actors)
        for key, actors in usable
        if key.split(":", 1)[0] in OFFICIAL_ACTOR_SITES and not given_only(_non_male(actors))
    ]
    others = [(key, actors) for key, actors in usable if key.split(":", 1)[0] not in OFFICIAL_ACTOR_SITES]
    return any(
        two_lists_agree([(off_key, off_actors), (key, actors)], current, identity)
        for off_key, off_actors in official_keys
        if any(matcher.same(a.name, b.name) for a in off_actors for b in current)
        for key, actors in others
        if site_group(key) != site_group(off_key)
    )


def unasked_cast_sites(raw: Mapping[str, Any] | None) -> list[str]:
    """(fork) 完整演员表来源里库里还没有快照的站 (按名字排序)."""
    have = {key.split(":", 1)[0] for key in (raw or {})}
    return sorted(site for site in COMPLETE_CAST_SITES if site not in have)


def weakly_supported(
    front: Sequence[tuple[str, Sequence[FilmActor]]],
    current: Sequence[FilmActor],
    identity: Mapping[str, ActorEntity],
) -> bool:
    """名单两人以上、有人只有一个独立站点组列了、又没有官方名单: 各站各漏各的, 名单可能还缺人. 只写名的官方署名不算官方名单."""
    usable = [(key, actors) for key, actors in front if key.split(":", 1)[0] not in NON_INDEPENDENT_SITES]
    names = _non_male(current)
    if len(names) < 2 or any(
        key.split(":", 1)[0] in OFFICIAL_ACTOR_SITES and _non_male(actors) and not given_only(_non_male(actors))
        for key, actors in usable
    ):
        return False
    matcher = costar_matcher(identity, [current, *(actors for _, actors in usable)])
    for name in names:
        groups = {site_group(key) for key, actors in usable if any(matcher.same(name, a.name) for a in actors)}
        if 0 < len(groups) < ACTOR_MIN_INDEPENDENT_SOURCES:
            return True
    return False


def agreeing_lists(
    lists: Sequence[tuple[str, Sequence[FilmActor]]], current: Sequence[FilmActor], identity: Mapping[str, ActorEntity]
) -> tuple[list[str], list[str]] | None:
    """通过核对的兜底结果里, 两个不同站点组给出的一致非男名单 (人数相同且互相都能对上); 没有返回 ``None``."""
    matcher = costar_matcher(identity, [current, *(actors for _, actors in lists)])
    named = [(site_group(key), _non_male(actors)) for key, actors in lists]
    for i, (group_a, names_a) in enumerate(named):
        for group_b, names_b in named[i + 1 :]:
            if group_a == group_b or not names_a or len(names_a) != len(names_b):
                continue
            if all(any(matcher.same(a, b) for b in names_b) for a in names_a):
                return names_a, names_b
    return None


def two_lists_agree(
    lists: Sequence[tuple[str, Sequence[FilmActor]]], current: Sequence[FilmActor], identity: Mapping[str, ActorEntity]
) -> bool:
    """有两个不同站点组给出一致的非男名单."""
    return agreeing_lists(lists, current, identity) is not None


def _pair_credits(
    credits: Sequence[str], full: Sequence[FilmActor], identity: Mapping[str, ActorEntity]
) -> list[FilmActor] | None:
    """只写名的署名逐个配上全名 (按署名的顺序): 只有一人时直接配; 多人时每个署名要恰好对得上一个全名 (``given_fits``), 且互不重复."""
    if len(credits) == 1:
        return [full[0].model_copy()]
    paired: list[FilmActor] = []
    used: set[int] = set()
    for credit in credits:
        fits = [
            index
            for index, item in enumerate(full)
            if given_fits(
                [credit],
                person_name_keys(credit),
                person_name_keys(item.name),
                (
                    entity.ids
                    if (entity := identity.get(item.name)) is not None and not entity.ambiguous
                    else frozenset()
                ),
                identity,
            )
        ]
        if len(fits) != 1 or fits[0] in used:
            return None
        used.add(fits[0])
        paired.append(full[fits[0]].model_copy())
    return paired


def _crosses_known_people(
    credits: Sequence[str], paired: Sequence[FilmActor], identity: Mapping[str, ActorEntity]
) -> bool:
    """(fork, 用户 12-20 第 18 条) 只写名的署名换成全名时不跨实体: 署名本身在演员库里唯一指向一个资料齐全、出演不少的实体, 要换成的全名又指向另一个实体
    (两个都是库里已确认的人) 时不自动换 -- 两站写的全名也可能是同名的另一个人, 交给身份核对 / 人工. 署名没命中、命中多个、只是占位或只有本片的实体不算已确认, 照常换."""
    for credit, full in zip(credits, paired, strict=True):
        given, target = identity.get(credit), identity.get(full.name)
        if given is None or target is None or given.ambiguous or target.ambiguous:
            continue
        if given.established and target.established and given.ids and target.ids and not given.ids & target.ids:
            return True
    return False


def upgrade_given_cast(
    current: Sequence[FilmActor],
    lists: Sequence[tuple[str, Sequence[FilmActor]]],
    identity: Mapping[str, ActorEntity],
) -> tuple[list[FilmActor], tuple[str, str]] | None:
    """当前名单的非男署名全是只写名的写法 (``given_only``), 而 ``lists`` (通过身份核对的完整演员表来源) 里两个不同站点组给出人数相同、
    互相对得上 (共演口径或假名归一后同名)、都写了全名的非男名单: 返回换成全名的名单 (男演员原样保留在原位) 与这两个来源键; 否则 ``None``."""
    credits = _non_male(current)
    if not given_only(credits):
        return None
    named = [
        (key, site_group(key), [item for item in actors if item.name and item.gender != ActorGender.MALE])
        for key, actors in lists
    ]
    for i, (key_a, group_a, full_a) in enumerate(named):
        for key_b, group_b, full_b in named[i + 1 :]:
            if group_a == group_b or not (len(full_a) == len(full_b) == len(credits)):
                continue
            if given_only([item.name for item in full_a]) or given_only([item.name for item in full_b]):
                continue
            matcher = costar_matcher(identity, [full_a, full_b])
            if not all(
                any(matcher.same(a.name, b.name) or person_name_keys(a.name) & person_name_keys(b.name) for b in full_b)
                for a in full_a
            ):
                continue
            paired = _pair_credits(credits, full_a, identity)
            if paired is None or _crosses_known_people(credits, paired, identity):
                continue
            replaced = iter(paired)
            return [
                item.model_copy() if item.gender == ActorGender.MALE or not item.name else next(replaced)
                for item in current
            ], (key_a, key_b)
    return None


def batches[T](items: Sequence[T], size: int = COSTAR_ASKED_AT_ONCE) -> list[list[T]]:
    """按路由顺序切批 (每批 ``size`` 个)."""
    return [list(items[i : i + size]) for i in range(0, len(items), size)]
