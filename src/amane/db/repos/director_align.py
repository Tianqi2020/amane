"""刮削写入导演时按比对键归到库里已有的实体 (fork, 台账 Q210).

片商 / 发行商 / 系列 / 标签在 ``facet_helpers.align_facets_to_existing`` 里已按比对键归并; 导演是列表字段, 原来没有这一步,
只差全半角 / 大小写 / 空格 / 中点的写法 (``[Jo]Style`` 与 ``［Jo］Style``) 各建一条实体. 这里补上: 库里没有同名实体、
但有比对键相同的实体时, 改用已有实体的名字 (同键有几条取关联影片最多的, 打平取 id 小的). 库里没有任何落点时保留原写法.
存量里已经分开的同键实体由导演查重 (``FACET_DEDUP``) 合并, 这里只防新增.
"""

from sqlalchemy import func
from sqlmodel import col, select
from sqlmodel.ext.asyncio.session import AsyncSession

from ...utils.name_key import match_key
from ..models import Director, Metadata, MetadataDirector

__all__ = ["align_directors_to_existing"]


async def _aligned_name(session: AsyncSession, name: str) -> str:
    if (await session.exec(select(col(Director.id)).where(col(Director.name) == name).limit(1))).first() is not None:
        return name
    key = match_key(name)
    if not key:
        return name
    rows = (
        await session.exec(
            select(col(Director.id), col(Director.name), func.count(col(MetadataDirector.metadata_id)))
            .outerjoin(MetadataDirector, col(MetadataDirector.director_id) == col(Director.id))
            .where(col(Director.match_key) == key)
            .group_by(col(Director.id))
        )
    ).all()
    if not rows:
        return name
    return min(rows, key=lambda row: (-row[2], row[0]))[1]


async def align_directors_to_existing(session: AsyncSession, meta: Metadata) -> None:
    """``meta.directors`` 里的每个名字归到库里已有的同键实体名, 归并后重复的去掉 (保序)."""
    if not meta.directors:
        return
    aligned = list(dict.fromkeys([await _aligned_name(session, name) for name in meta.directors]))
    if aligned != list(meta.directors):
        meta.directors = aligned
