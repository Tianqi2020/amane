"""类别 -> 重审器. 重审器要仓库与当前热配置, 由调用方 (路由 / 任务处理器) 现建."""

from __future__ import annotations

from typing import TYPE_CHECKING

from .facet_dedup import FacetDedupRejudger
from .identity import IdentityRejudger
from .image import ImageRejudger
from .protocol import RejudgeKind, Rejudger

if TYPE_CHECKING:
    from ...config import HotSettings
    from ...db.repository import Repository


def implemented_kinds() -> list[RejudgeKind]:
    """已实现重审的类别 (其余类别的接口返回 501)."""
    return [RejudgeKind.IDENTITY, RejudgeKind.FACET_DEDUP, RejudgeKind.IMAGE]


def build_rejudger(kind: RejudgeKind, repo: Repository, hot: HotSettings) -> Rejudger | None:
    if kind is RejudgeKind.IDENTITY:
        return IdentityRejudger(repo, hot)
    if kind is RejudgeKind.FACET_DEDUP:
        return FacetDedupRejudger(repo, hot)
    if kind is RejudgeKind.IMAGE:
        return ImageRejudger(repo, hot)
    return None
