"""(fork) 共演缺口 (``RescueTrigger.COSTAR_GAP``) 触发的第三段少走一次 (台账 Q212): 纯函数, 不读配置与数据库.

起因: 下架片只因「名单可能漏人」触发兜底, 却几乎没有收获 (12-15 的 118 部里 117 部走兜底, costar_gap 60 部, 一部没采纳), 每部多等一轮限速排队.
三处收窄, 设置 ``scraping.costar_gap_narrow`` 关闭即回到旧行为:

1. **官方名单齐全就不触发** (``official_cast_settled``): 前两段有官方来源 (DMM / 片商官网等, ``OFFICIAL_ACTOR_SITES``) 给了与当前名单有交集的名单,
   且每个列了名单的来源 (旧 NFO 不算) 的非男人数都与当前名单一致, 并且官方名单与至少一个非官方独立站点组人数和成员都一致 (``two_lists_agree``):
   只有官方一份名单时不算齐全 (官方没列某人不算反证), 另有一个独立站点组印证才不触发. 第三段站已有缓存快照时不受收窄限制 (``cached_full_cast``, 缓存优先, 不联网).
2. **只问能给完整演员表的站** (``COMPLETE_CAST_SITES``): 只因共演缺口触发时, 其余兜底站 (存档站本来就跳过; javtrailers / surugaya 的演员栏只是商品页上的摘录) 不请求.
3. **两站一致即停** (``batches`` + ``two_lists_agree``): 这些站按路由顺序每两个一批请求; 一批请求完后, 通过身份核对的结果里已有两个独立站点组给出一致的
   非男名单就不再请求后面的站.

接入点: ``engine._costar_gap`` 与 ``engine._collect_rescue`` 标 ``(fork)`` 处.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from ..enums import ActorGender
from .actor_merge import NON_INDEPENDENT_SITES, OFFICIAL_ACTOR_SITES, costar_matcher, site_group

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
    且官方名单与至少一个非官方站点组人数和成员都一致."""
    usable = [(key, actors) for key, actors in front if key.split(":", 1)[0] not in NON_INDEPENDENT_SITES]
    want = len(_non_male(current))
    if not want:
        return False
    matcher = costar_matcher(identity, [current, *(actors for _, actors in usable)])
    official = [
        actors
        for key, actors in usable
        if key.split(":", 1)[0] in OFFICIAL_ACTOR_SITES
        and any(matcher.same(a.name, b.name) for a in actors for b in current)
    ]
    if not official:
        return False
    if not all(len(_non_male(actors)) == want for _, actors in usable if _non_male(actors)):
        return False
    official_keys = [(key, actors) for key, actors in usable if key.split(":", 1)[0] in OFFICIAL_ACTOR_SITES]
    others = [(key, actors) for key, actors in usable if key.split(":", 1)[0] not in OFFICIAL_ACTOR_SITES]
    return any(
        two_lists_agree([(off_key, off_actors), (key, actors)], current, identity)
        for off_key, off_actors in official_keys
        if any(matcher.same(a.name, b.name) for a in off_actors for b in current)
        for key, actors in others
        if site_group(key) != site_group(off_key)
    )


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


def batches[T](items: Sequence[T], size: int = COSTAR_ASKED_AT_ONCE) -> list[list[T]]:
    """按路由顺序切批 (每批 ``size`` 个)."""
    return [list(items[i : i + size]) for i in range(0, len(items), size)]
