"""功能标签的取值解析与收藏态查询.

``HotSettings.feature_tags`` 保存「功能标识 → 用户标签名」的映射. 端点按名称取标签行, 再交给
repository 写入或查询, 因此调用方不读配置, 也不缓存名称: 改名后下一次调用即落在新名上.
"""

from collections.abc import Sequence

from sqlalchemy import false  # (fork)
from sqlalchemy.dialects import sqlite
from sqlmodel import col, select

from ...config.manager import HotSettings
from ...db.models import ActorUserTag, MetadataUserTag  # (fork)
from ...db.repo_types import UserTagScope
from ...db.repository import Repository


async def favorite_tag_id(repo: Repository, hot: HotSettings) -> int | None:
    """收藏功能占用的标签 id; 标签尚未建立时为空 (无人收藏).

    标签按名称解析, 影片与演员共用同一行, 因此没有 scope.
    """
    tag = await repo.find_user_tag(hot.feature_tags.favorite)
    return tag.id if tag is not None else None


async def favorited_ids(
    repo: Repository,
    hot: HotSettings,
    ids: Sequence[int],
    *,
    scope: UserTagScope = "metadata",
) -> set[int]:
    """这批条目中已收藏的 id; 供列表与详情填 ``is_favorite``."""
    tag_id = await favorite_tag_id(repo, hot)
    if tag_id is None:
        return set()
    return await repo.list_user_tag_marked_ids(user_tag_id=tag_id, entity_ids=ids, scope=scope)


async def favorite_id_subquery(repo: Repository, hot: HotSettings, scope: UserTagScope) -> str:
    """(fork) 收藏的影片或演员 id 子查询, 给列表的 ``id_subquery_sql`` (只看收藏); 收藏标签尚未建立时为空集.

    只含整数 id 常量, 可安全内联成 SQL 文本.
    """
    tag_id = await favorite_tag_id(repo, hot)
    member, tag = (
        (col(MetadataUserTag.metadata_id), col(MetadataUserTag.user_tag_id))
        if scope == "metadata"
        else (col(ActorUserTag.actor_id), col(ActorUserTag.user_tag_id))
    )
    stmt = select(member.label("id")).where(tag == tag_id if tag_id is not None else false())
    return str(stmt.compile(dialect=sqlite.dialect(), compile_kwargs={"literal_binds": True}))


def intersect_id_subqueries(first: str | None, second: str) -> str:
    """(fork) 两个 id 子查询取交集 (查询预设 + 只看收藏)."""
    return second if first is None else f"{first} INTERSECT {second}"
