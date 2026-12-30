"""(fork) 每个人的来源 (Q336): 聚合结束时按全部可用快照逐个比写法与来源人物编号, 列出「哪些站列了她」, 不改任何取值.

**负责: S2 依据与解释** (本文件只有签名与说明; 数据类在 ``lineage/cast_changes.py``, 分工见那里顶部).

- 用引擎里已有的 ``state.actor_sources`` (合并补入的人 → 完整来源键) 与 ``_Matcher(state.actor_identity)`` (同一人判断, 含演员库别名),
  逐个快照比写法 (``match_key`` / ``costar_pieces``) 与 ``source_person_id``, 得出 ``SiteListing``. SDDE-729 型: 五个站都列了就要五项都在.
- ``item_sources["actors"]`` 现在只取 ``keys[0]`` (``engine.py``), 这里不动它, 另外导出完整的一份 (``AggregateResult.cast_evidence``, S2 在
  ``aggregate/models.py`` 加字段, 在 ``engine.py`` 收尾处填).
- 名单外、但有来源列了的人 (被筛掉 / 待审 / 判男优...) 也给一项 (``in_cast=False``), 删人时解释器要知道「还有谁列她」.
- 资料页 (``PageListing``): 取 ``cast_ruling`` 读到的「资料页列了本片」的人 (``load_cast_pages``) 与身份核对结果; 没读的留空, 不另发请求.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping
from typing import TYPE_CHECKING

from ..lineage.cast_changes import CastEvidence

if TYPE_CHECKING:
    from .engine import ExecutionState


def build_cast_evidence(state: ExecutionState) -> dict[str, CastEvidence]:
    """名字 → 这个人的来源 (S2 实现). 键: 名单上的人用名单写法; 名单外的人用第一个列了她的来源里的写法 (同一人只一项).
    纯函数, 不发请求、不读库; 沙盒 (离线重算) 里同样可用."""
    raise NotImplementedError("S2: aggregate/cast_evidence.py::build_cast_evidence")


def lookup(
    evidence: Mapping[str, CastEvidence],
    name: str,
    *,
    actor_id: int | None = None,
    same_person: Callable[[str, str], bool] | None = None,
) -> CastEvidence | None:
    """按写法 (再按演员 id、``same_person``) 找一个人的来源 (S2 实现). 删人时用改前名单的写法来找, 名单里的写法可能已改成展示名.
    ``same_person`` 缺省按 ``match_key`` 相同."""
    raise NotImplementedError("S2: aggregate/cast_evidence.py::lookup")


__all__ = ["build_cast_evidence", "lookup"]
