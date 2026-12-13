"""落盘前确认: 影片还有待审项 (字段冲突、演员 / 片商写法、打码还原、共演、封面) 时整理前搁置, 待人工处理后放行.

未决项的来源与归拢见 ``db/repos/unresolved.py``; 本模块只做整理用的筛选与说明. 门槛在整理内部判 (同 ``identity_gate``),
已经在队列里的整理任务同样被拦下; 搁置的文件不移动、不写 NFO、不动图片.
"""

from collections import Counter
from collections.abc import Collection, Iterable, Mapping

from ..db.models import UnresolvedKind
from ..db.repos.unresolved import UnresolvedItem


def gate_kinds(names: Iterable[str]) -> frozenset[UnresolvedKind]:
    """设置里的类别名 (``nfo.gate_kinds``) -> 枚举; 不认识的忽略."""
    known = {kind.value: kind for kind in UnresolvedKind}
    return frozenset(known[name] for name in names if name in known)


def unresolved_gate(
    items: Mapping[int, list[UnresolvedItem]], metadata_id: int | None, kinds: Collection[UnresolvedKind]
) -> list[UnresolvedItem]:
    """这部片挡落盘的未决项 (只算 ``kinds`` 里的类别); 空表示可以整理."""
    if metadata_id is None:
        return []
    return [item for item in items.get(metadata_id, ()) if item.kind in kinds]


def describe(held: Iterable[UnresolvedItem]) -> str:
    """类别与条数的一行说明, 例 ``nfo_field×2, image×1``."""
    counts = Counter(item.kind.value for item in held)
    return ", ".join(f"{kind}×{n}" for kind, n in sorted(counts.items()))
