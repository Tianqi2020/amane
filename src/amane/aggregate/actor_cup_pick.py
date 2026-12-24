"""(fork) 罩杯跟着胸围走: 两项说的是同一次测量, 不能一项取自这个站、一项取自那个站.

胸围按各站计票, 罩杯按资料来源顺序取第一个; 顺序在前的站给的胸围落选时, 它的罩杯配不上选出的胸围 (J 罩杯配 83 厘米).
"""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Callable, Mapping, Sequence
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from ..crawlers.actor import ActorMetadata
    from .actor import AggregatedActor

__all__ = ["pair_cup_with_bust"]


def pair_cup_with_bust(
    out: AggregatedActor,
    kept: Mapping[str, ActorMetadata],
    order: Sequence[str],
    *,
    bust: object,
    tolerance: int,
    group_of: Callable[[str], str],
) -> None:
    """``out`` 的罩杯所在的站给的胸围与选出的 ``bust`` 差出 ``tolerance`` 时, 换成胸围对得上的站里最多来源组写的罩杯 (同票按 ``order``).

    那个站没写胸围、胸围对得上的站里有一家写着同样的罩杯、或没有一家胸围对得上时不动."""
    picked = kept.get(out.field_sources.get("cup") or "")
    if not isinstance(bust, int) or picked is None or picked.bust is None or abs(picked.bust - bust) <= tolerance:
        return
    groups: dict[str, set[str]] = defaultdict(set)
    first: dict[str, str] = {}
    for site in order:
        meta = kept.get(site)
        if meta is None or not meta.cup or meta.bust is None or abs(meta.bust - bust) > tolerance:
            continue
        groups[meta.cup].add(group_of(site))
        first.setdefault(meta.cup, site)
    if not groups or out.cup in groups:
        return
    out.cup = max(groups, key=lambda cup: len(groups[cup]))  # 同票时取先出现的, 即资料来源顺序在前的
    out.field_sources["cup"] = first[out.cup]
