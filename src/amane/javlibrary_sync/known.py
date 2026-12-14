"""从已有记录取 JavLibrary 的写接口影片 id (``$ajaxid``), 免得为它再打开一次详情页.

来源顺序 (调用方按序试): 账本 → 影片 raw 快照里的 ``ajax_id`` (新刮削才有) → 已留存的详情页原文 (``sources.db`` 里该片 JavLibrary 快照
关联的页面观测, 原文在 ``raw-pages.db``). 本模块只做最后一项.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

import structlog

from ..crawlers.sites.javlibrary import parse_ajax_id

if TYPE_CHECKING:
    from ..sources import RawPageStore, SourcesStore

logger = structlog.get_logger()

_MAX_PAGES = 5
"""每部片最多读几份留存的页面 (最新的优先; 检索页没有 ``$ajaxid``, 详情页才有)."""

_PAGES_SQL = (
    "SELECT pf.page_sha256 FROM page_fetches pf JOIN snapshots s ON s.id = pf.snapshot_id "
    "WHERE s.subject_kind = 'movie' AND s.site_key = 'javlibrary' AND s.metadata_id = ? "
    "AND pf.page_sha256 IS NOT NULL ORDER BY pf.fetched_at DESC, pf.id DESC LIMIT ?"
)


class StoredPageReader:
    def __init__(self, sources: SourcesStore | None, pages: RawPageStore | None) -> None:
        self._sources = sources
        self._pages = pages

    async def ajax_id(self, metadata_id: int) -> str | None:
        """留存的详情页里的写接口影片 id; 没留存 / 库不可用 / 页面里没有返回 ``None`` (库不可用只记 warning, 由调用方走网络兜底)."""
        if self._sources is None or self._pages is None:
            return None
        try:
            conn = await self._sources.connection()
            async with conn.execute(_PAGES_SQL, (metadata_id, _MAX_PAGES)) as cur:
                shas = [str(row[0]) for row in await cur.fetchall()]
            for sha in shas:
                body = await self._pages.get(sha)
                if body is None:
                    continue
                found = parse_ajax_id(body.decode("utf-8", errors="replace"))
                if found:
                    return found
        except Exception:
            logger.warning("javlibrary stored page lookup failed", metadata_id=metadata_id, exc_info=True)
        return None
