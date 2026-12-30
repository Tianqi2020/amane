"""落盘前确认的组合重审: 按固定顺序把各类待审行依次重审一遍 (分类重名 -> NFO 字段 -> 共演 -> 视频身份 -> 打码 -> 封面 -> 演员字段).

落盘前确认页列的是「被待审挡下」的影片, 它们的待审行就是各类的全部待审行, 所以这里只是组合调用各类重审器, 只清待审行 (撤回 / 自动处理,
全部可撤销): 绝不写 ``organize_gate_overrides``、不重新排队整理 (整理只由用户本人在软件里发起). 行 id 编成 ``类别序号 * 10^9 + 原 id``
以在一次预估里并存; 日志仍按各类自己的类别记.
"""

from __future__ import annotations

import dataclasses
from collections.abc import Sequence
from typing import TYPE_CHECKING, Any

from .actor_field import ActorFieldRejudger
from .costar import CostarRejudger
from .facet_dedup import FacetDedupRejudger
from .identity import IdentityRejudger
from .image import ImageRejudger
from .nfo_field import NfoFieldRejudger
from .protocol import ApplyResult, RejudgeContext, RejudgeKind, RejudgeScope, RejudgeVerdict
from .unmask import UnmaskRejudger

if TYPE_CHECKING:
    from ...media.resource_store import ResourceStore

_STRIDE = 10**9
_MEMBERS: tuple[type, ...] = (
    FacetDedupRejudger,
    NfoFieldRejudger,
    CostarRejudger,
    IdentityRejudger,
    UnmaskRejudger,
    ImageRejudger,
    ActorFieldRejudger,
)


def _encode(index: int, row_id: int) -> int:
    if not 0 < row_id < _STRIDE:  # 不用 assert: ``python -O`` 会去掉, 越界值会落进下一个子类别的编码区间
        raise ValueError(f"行 id {row_id} 超出组合编码范围")
    return index * _STRIDE + row_id


class UnresolvedRejudger:
    kind = RejudgeKind.UNRESOLVED

    def __init__(self, repo: Any, hot: Any, store: ResourceStore | None = None) -> None:
        # (fork) 封面类要读图片缓存才能判「少数服从多数」.
        self._members = [cls(repo, hot, store) if cls is ImageRejudger else cls(repo, hot) for cls in _MEMBERS]

    async def candidates(self, scope: RejudgeScope) -> list[int]:
        out: list[int] = []
        for index, member in enumerate(self._members):
            ids = await member.candidates(self._scope_for(index, scope))
            out.extend(_encode(index, i) for i in ids)
        return out

    def _scope_for(self, index: int, scope: RejudgeScope) -> RejudgeScope:
        if scope.ids is None:
            return RejudgeScope(metadata_ids=scope.metadata_ids)
        return RejudgeScope(
            ids=[i % _STRIDE for i in scope.ids if i // _STRIDE == index], metadata_ids=scope.metadata_ids
        )

    async def digest(self, scope: RejudgeScope) -> list[tuple[int, str]]:
        out: list[tuple[int, str]] = []
        for index, member in enumerate(self._members):
            out.extend((_encode(index, i), snap) for i, snap in await member.digest(self._scope_for(index, scope)))
        return out

    def log_key(self, row_id: int) -> tuple[str, int]:
        """(fork) 组合行在重审日志里记的 (子类别, 子类别内的行 id)."""
        index, member_row = divmod(row_id, _STRIDE)
        return self._members[index].kind.value, member_row

    def group_of(self, row_id: int) -> str:
        return str(row_id // _STRIDE)

    async def judge_all(self, ids: Sequence[int]) -> list[RejudgeVerdict]:
        out: list[RejudgeVerdict] = []
        for index, member in enumerate(self._members):
            mine = [i % _STRIDE for i in ids if i // _STRIDE == index]
            out.extend(
                dataclasses.replace(
                    v,
                    row_id=_encode(index, v.row_id),
                    subject=f"[{member.kind.value}] {v.subject}",
                    detail={**v.detail, "member": index},
                )
                for v in await member.judge_all(mine)
            )
        return out

    async def apply(self, verdict: RejudgeVerdict, ctx: RejudgeContext) -> ApplyResult:
        index, row_id = divmod(verdict.row_id, _STRIDE)
        member = self._members[index]
        return await member.apply(dataclasses.replace(verdict, row_id=row_id), ctx)
