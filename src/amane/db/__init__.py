from typing import TYPE_CHECKING

from .engine import create_async_engine_from_path, get_session
from .models import (
    SCRAPE_FACET_KINDS,
    Actor,
    ActorSortField,
    AgentSession,
    AgentSessionStatus,
    Comment,
    Director,
    FacetFilmRule,
    FacetFilmRuleRemoval,
    FacetKind,
    FacetNameRevert,
    FacetRule,
    FacetRuleAction,
    FacetRuleChange,
    FacetSortField,
    Feed,
    FeedItem,
    FeedItemReadState,
    FeedItemState,
    Library,
    MediaFile,
    MediaFileStatus,
    MediaSortField,
    Metadata,
    MetadataSortField,
    Publisher,
    Resource,
    RoutineType,
    SavedQuery,
    SavedQueryEntity,
    Schedule,
    Series,
    SortOrder,
    Studio,
    Tag,
    Task,
    TaskLink,
    TaskSortField,
    TaskStatus,
    TaskType,
    UserTag,
)
from .repo_types import FacetItem

# (fork) Repository 用到时才导入: 仓库层依赖 amane.undo, amane.undo 又依赖本包的 undo_models 等子模块.
# 在这里顶层导入会让先导入 amane.undo (或它的任一子模块) 时成环, PyInstaller 收集子模块时就报这个错.
if TYPE_CHECKING:
    from .repository import Repository

__all__ = [
    "SCRAPE_FACET_KINDS",
    "Actor",
    "ActorSortField",
    "AgentSession",
    "AgentSessionStatus",
    "Comment",
    "Director",
    "FacetFilmRule",
    "FacetFilmRuleRemoval",
    "FacetItem",
    "FacetKind",
    "FacetNameRevert",
    "FacetRule",
    "FacetRuleAction",
    "FacetRuleChange",
    "FacetSortField",
    "Feed",
    "FeedItem",
    "FeedItemReadState",
    "FeedItemState",
    "Library",
    "MediaFile",
    "MediaFileStatus",
    "MediaSortField",
    "Metadata",
    "MetadataSortField",
    "Publisher",
    "Repository",
    "Resource",
    "RoutineType",
    "SavedQuery",
    "SavedQueryEntity",
    "Schedule",
    "Series",
    "SortOrder",
    "Studio",
    "Tag",
    "Task",
    "TaskLink",
    "TaskSortField",
    "TaskStatus",
    "TaskType",
    "UserTag",
    "create_async_engine_from_path",
    "get_session",
]

if not TYPE_CHECKING:  # 类型检查看上面的导入, 这样拼错的属性名仍会报出来

    def __getattr__(name: str) -> object:
        if name == "Repository":
            from .repository import Repository

            return Repository
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
