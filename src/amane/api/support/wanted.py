"""(fork) 影片的「想要」「拥有」: 想要 = 下载列表里进行中的请求; 拥有 = 有在库视频, 或有资料且 115 上有云端数据."""

from collections.abc import Sequence

from sqlalchemy import false
from sqlalchemy.dialects import sqlite
from sqlmodel import col, select

from ...cloud115.classify import Cloud115Category, match_key
from ...db.models import Metadata
from ...db.repos.downloads import STATUS_ACTIVE
from ...db.repository import Repository
from ...javlibrary_sync.codes import fold_key


async def _wanted_keys(repo: Repository) -> set[str]:
    return {fold_key(row.number) for row in await repo.download_list([STATUS_ACTIVE])}


async def wanted_and_owned(
    repo: Repository, items: Sequence[Metadata], with_video: set[int]
) -> tuple[set[int], set[int]]:
    """这批条目里 (想要的 id, 拥有的 id). ``with_video``: 已知有在库视频的 id."""
    wanted = await _wanted_keys(repo)
    keys = {m.id: match_key(m.number) for m in items if m.id is not None}
    stored = {
        found.match_key
        for found in await repo.cloud115_for_keys({k for k in keys.values() if k})
        if found.category in (Cloud115Category.VIDEO, Cloud115Category.ARCHIVE)
    }
    wanted_ids = {m.id for m in items if m.id is not None and fold_key(m.number) in wanted}
    owned_ids = with_video | {mid for mid, key in keys.items() if key and key in stored}
    return wanted_ids, owned_ids


async def wanted_id_subquery(repo: Repository) -> str:
    """只看想要的影片 id 子查询 (给列表的 ``id_subquery_sql``). 只含整数 id 常量, 可安全内联成 SQL 文本."""
    ids = await repo.javlibrary_metadata_ids(await _wanted_keys(repo))
    condition = col(Metadata.id).in_(sorted(ids)) if ids else false()
    stmt = select(col(Metadata.id).label("id")).where(condition)
    return str(stmt.compile(dialect=sqlite.dialect(), compile_kwargs={"literal_binds": True}))
