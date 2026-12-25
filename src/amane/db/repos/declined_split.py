"""(fork) 待审提案里不能带着用户驳回过的一对: 批准整组就会把它们合并."""

from __future__ import annotations

from collections.abc import Collection, Sequence
from itertools import combinations

from ..repo_types import FacetGroupDraft

__all__ = ["split_declined"]


def split_declined(
    draft: FacetGroupDraft,
    declined: Sequence[frozenset[str]],
    *,
    linked: Collection[frozenset[str]] | None = None,
) -> list[FacetGroupDraft]:
    """把同属某个驳回过的集合的名字分到不同的组里, 每组只剩没定过的关系; 不含驳回过的一对时原样返回.

    按提案顺序 (建议的规范名排最前) 逐组收名字, 收到没有可加的为止; 只剩一个名字的组不提. 拆过的提案在理由里写明哪两个被驳回过.
    ``linked``: 哪些名字对有直接依据 (组是靠传递连起来的时候给). 给了就只收与组里某个名字有直接依据的, 免得拆掉中间人之后
    把两个毫无依据的名字凑成一组; 不给 = 组里两两都算有依据.
    """

    def judged(a: str, b: str) -> bool:
        return any(a in known and b in known for known in declined)

    first = draft.suggested_canonical
    ordered = sorted(dict.fromkeys(draft.names), key=lambda name: name != first)
    pairs = [(a, b) for a, b in combinations(ordered, 2) if judged(a, b)]
    if not pairs:
        return [draft]

    def fits(name: str, group: list[str]) -> bool:
        if any(judged(other, name) for other in group):
            return False
        return linked is None or any(frozenset((other, name)) in linked for other in group)

    groups: list[list[str]] = []
    rest = ordered
    while rest:
        group = [rest[0]]
        while (found := next((n for n in rest if n not in group and fits(n, group)), None)) is not None:
            group.append(found)
        groups.append(group)
        rest = [n for n in rest if n not in group]
    listed = "; ".join(f"{a}、{b}" for a, b in pairs)
    note = f"其中 {listed} 你驳回过, 已拆开, 这里只提没定过的部分"
    return [
        draft.model_copy(
            update={
                "names": group,
                "suggested_canonical": first if first in group else group[0],
                "reason": f"{note} | {draft.reason}" if draft.reason else note,
            }
        )
        for group in groups
        if len(group) > 1
    ]
