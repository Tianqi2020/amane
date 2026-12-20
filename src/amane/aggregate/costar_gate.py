"""(fork) 共演缺口 (``RescueTrigger.COSTAR_GAP``) 触发的第三段少走一次 (台账 Q212): 纯函数, 不读配置与数据库.

起因: 下架片只因「名单可能漏人」触发兜底, 却几乎没有收获 (12-15 的 118 部里 117 部走兜底, costar_gap 60 部, 一部没采纳), 每部多等一轮限速排队.
三处收窄, 设置 ``scraping.costar_gap_narrow`` 关闭即回到旧行为:

1. **官方名单齐全就不触发** (``official_cast_settled``): 前两段有官方来源 (DMM / 片商官网等, ``OFFICIAL_ACTOR_SITES``) 给了与当前名单有交集的名单,
   且每个列了名单的来源 (旧 NFO 不算) 的非男人数都与当前名单一致: 官方名单是出演者的依据, 人数对得上说明没有漏人, 不为「只有一个站点组」请求兜底.
   官方名单只写名不写姓 (``given_name.given_only``) 时不算: 说明不了是谁, 全名要靠完整演员表的来源.
2. **只问能给完整演员表的站** (``COMPLETE_CAST_SITES``): 只因共演缺口触发时, 其余兜底站 (存档站本来就跳过; javtrailers / surugaya 的演员栏只是商品页上的摘录) 不请求.
3. **两站一致即停** (``batches`` + ``two_lists_agree``): 这些站按路由顺序每两个一批请求; 一批请求完后, 通过身份核对的结果里已有两个独立站点组给出一致的
   非男名单就不再请求后面的站.

另有 (不随设置关闭) **只写名的官方名单换全名** (``upgrade_given_cast``): 非男署名全是只写名的写法时, 两个独立站点组的完整演员表一致给出全名, 名单换成全名,
原署名留作括号写法 (写库时并进该演员的别名).

接入点: ``engine._costar_gap`` 与 ``engine._collect_rescue`` 标 ``(fork)`` 处.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from ..enums import ActorGender
from ..parsing.actor_name import split_actor_aliases
from .actor_merge import NON_INDEPENDENT_SITES, OFFICIAL_ACTOR_SITES, costar_matcher, site_group
from .given_name import given_fits, given_only
from .identity import person_name_keys

if TYPE_CHECKING:
    from collections.abc import Mapping, Sequence

    from ..crawlers.models import FilmActor
    from .actor_merge import ActorEntity

__all__ = [
    "COMPLETE_CAST_SITES",
    "COSTAR_AGREED",
    "COSTAR_ASKED_AT_ONCE",
    "NOT_FULL_CAST",
    "batches",
    "official_cast_settled",
    "two_lists_agree",
    "upgrade_given_cast",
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
    """官方来源名单齐全且各来源人数一致: 前两段有官方来源的名单与当前名单有交集, 且每个列了名单的来源 (旧 NFO 不算) 非男人数都等于当前名单的.
    非男署名全是只写名的官方名单不算 (``given_only``)."""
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
    return all(len(_non_male(actors)) == want for _, actors in usable if _non_male(actors))


def two_lists_agree(
    lists: Sequence[tuple[str, Sequence[FilmActor]]], current: Sequence[FilmActor], identity: Mapping[str, ActorEntity]
) -> bool:
    """通过核对的兜底结果里, 有两个不同站点组给出一致的非男名单 (人数相同且互相都能对上)."""
    matcher = costar_matcher(identity, [current, *(actors for _, actors in lists)])
    named = [(site_group(key), _non_male(actors)) for key, actors in lists]
    for i, (group_a, names_a) in enumerate(named):
        for group_b, names_b in named[i + 1 :]:
            if group_a == group_b or not names_a or len(names_a) != len(names_b):
                continue
            if all(any(matcher.same(a, b) for b in names_b) for a in names_a):
                return True
    return False


def _with_credit(full: FilmActor, credit: str) -> FilmActor:
    """全名署名带上原来只写名的写法 (括号写法); 全名本身已含这个写法 (比对键相同) 时不重复."""
    canonical, aliases = split_actor_aliases(full.name)
    if person_name_keys(credit) & person_name_keys(full.name):
        return full.model_copy()
    written = "、".join(dict.fromkeys([*aliases, credit]))
    return full.model_copy(update={"name": f"{canonical}（{written}）"})


def _pair_credits(
    credits: Sequence[str], full: Sequence[FilmActor], identity: Mapping[str, ActorEntity]
) -> list[FilmActor] | None:
    """只写名的署名逐个配上全名: 只有一人时直接配; 多人时每个署名要恰好对得上一个全名 (``given_fits``), 且互不重复."""
    if len(credits) == 1:
        return [_with_credit(full[0], credits[0])]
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
        paired.append(_with_credit(full[fits[0]], credit))
    return paired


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
            if paired is None:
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
