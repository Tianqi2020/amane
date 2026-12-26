"""类别 -> 重审器. 重审器要仓库与当前热配置, 由调用方 (路由 / 任务处理器) 现建."""

from __future__ import annotations

from typing import TYPE_CHECKING

from .actor_field import ActorFieldRejudger
from .costar import CostarRejudger
from .facet_dedup import FacetDedupRejudger
from .identity import IdentityRejudger
from .image import ImageRejudger
from .nfo_field import NfoFieldRejudger
from .protocol import RejudgeKind, Rejudger
from .simple_rows import DuplicateRejudger, SeriesFolderRejudger
from .unmask import UnmaskRejudger
from .unresolved import UnresolvedRejudger

if TYPE_CHECKING:
    from ...config import HotSettings
    from ...db.repository import Repository
    from ...media.resource_store import ResourceStore


def implemented_kinds() -> list[RejudgeKind]:
    """已实现重审的类别 (其余类别的接口返回 501)."""
    return [
        RejudgeKind.NFO_FIELD,
        RejudgeKind.IDENTITY,
        RejudgeKind.FACET_DEDUP,
        RejudgeKind.COSTAR,
        RejudgeKind.UNMASK,
        RejudgeKind.IMAGE,
        RejudgeKind.SERIES_FOLDER,
        RejudgeKind.DUPLICATE,
        RejudgeKind.ACTOR_FIELD,
        RejudgeKind.UNRESOLVED,
    ]


def build_rejudger(
    kind: RejudgeKind, repo: Repository, hot: HotSettings, store: ResourceStore | None = None
) -> Rejudger | None:
    if kind is RejudgeKind.NFO_FIELD:
        return NfoFieldRejudger(repo, hot)
    if kind is RejudgeKind.SERIES_FOLDER:
        return SeriesFolderRejudger(repo, hot)
    if kind is RejudgeKind.DUPLICATE:
        return DuplicateRejudger(repo, hot)
    if kind is RejudgeKind.ACTOR_FIELD:
        return ActorFieldRejudger(repo, hot)
    if kind is RejudgeKind.UNRESOLVED:
        return UnresolvedRejudger(repo, hot, store)
    if kind is RejudgeKind.COSTAR:
        return CostarRejudger(repo, hot)
    if kind is RejudgeKind.UNMASK:
        return UnmaskRejudger(repo, hot)
    if kind is RejudgeKind.IDENTITY:
        return IdentityRejudger(repo, hot)
    if kind is RejudgeKind.FACET_DEDUP:
        return FacetDedupRejudger(repo, hot)
    if kind is RejudgeKind.IMAGE:
        return ImageRejudger(repo, hot, store)
    return None
