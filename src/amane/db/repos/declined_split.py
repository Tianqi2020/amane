"""(fork) 待审提案里不能带着用户驳回过的一对: 批准整组就会把它们合并."""

from __future__ import annotations

from collections.abc import Sequence

from ..repo_types import FacetGroupDraft

__all__ = ["split_declined"]


def split_declined(draft: FacetGroupDraft, declined: Sequence[frozenset[str]]) -> list[FacetGroupDraft]:
    """把同属某个驳回过的集合的名字分到不同的组里, 每组只剩没定过的关系; 不含驳回过的一对时原样返回.

    按提案顺序 (建议的规范名排最前) 依次放进第一个没有冲突的组; 只剩一个名字的组不提. 拆过的提案在理由里写明哪两个被驳回过.
    """

    def judged(a: str, b: str) -> bool:
        return any(a in known and b in known for known in declined)

    first = draft.suggested_canonical
    ordered = sorted(dict.fromkeys(draft.names), key=lambda name: name != first)
    groups: list[list[str]] = []
    pairs: list[tuple[str, str]] = []
    for name in ordered:
        conflicts = [(other, name) for group in groups for other in group if judged(other, name)]
        pairs += conflicts
        home = next((g for g in groups if not any(judged(other, name) for other in g)), None)
        if home is None:
            groups.append([name])
        else:
            home.append(name)
    if not pairs:
        return [draft]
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
