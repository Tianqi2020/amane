"""从已留存的 avbase 网页里取作品关系: 刮削时抓过的页面不必再联网查一次.

只读第一层的页面观测 (``page_fetches``) 与原文库, 按行号续读, 读到哪记在 ``CompilationStore``.
"""

from __future__ import annotations

import asyncio
from typing import TYPE_CHECKING

from .avbase import AvbaseWork, parse_works
from .lookup import HOST
from .store import ARCHIVE_CURSOR

if TYPE_CHECKING:
    from ..sources import RawPageStore, SourcesStore
    from .store import CompilationStore

__all__ = ["read_archived_pages"]

PARSER = "archive_parser"
_PARSER_VERSION = "2"
"""解析网页的方法变了就加一, 留存的网页从头再读一遍."""
_BATCH = 50
_SQL = (
    "SELECT id, page_sha256, fetched_at FROM page_fetches"
    f" WHERE id > ? AND url LIKE 'https://{HOST}/works%' AND page_sha256 IS NOT NULL ORDER BY id LIMIT {_BATCH}"
)


async def read_archived_pages(store: CompilationStore, sources: SourcesStore, pages: RawPageStore) -> int:
    """把上次之后新留存的页面读进 ``store``, 返回读到的作品数."""
    if await store.get_state(PARSER) != _PARSER_VERSION:
        await store.set_state(ARCHIVE_CURSOR, "0")
        await store.set_state(PARSER, _PARSER_VERSION)
    cursor = int(await store.get_state(ARCHIVE_CURSOR) or 0)
    connection = await sources.connection()
    seen: set[str] = set()
    count = 0
    while True:
        async with connection.execute(_SQL, (cursor,)) as cur:
            rows = [(int(row[0]), str(row[1]), str(row[2])) for row in await cur.fetchall()]
        if not rows:
            return count
        for _, sha, fetched_at in rows:
            if sha in seen:
                continue
            seen.add(sha)
            body = await pages.get(sha)
            if body is None:
                continue
            works = await asyncio.to_thread(_parse, body, fetched_at)
            await store.put_works(works)
            count += len(works)
        cursor = rows[-1][0]
        await store.set_state(ARCHIVE_CURSOR, str(cursor))


def _parse(body: bytes, fetched_at: str) -> list[AvbaseWork]:
    return parse_works(body.decode("utf-8", errors="replace"), fetched_at=fetched_at) or []
