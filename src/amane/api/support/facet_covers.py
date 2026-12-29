"""(fork) 分类列表的海报模式: 给一页分类附上代表影片的海报 (取法见 ``db/repos/facet_covers.py``)."""

from collections.abc import Sequence
from typing import Final

from ...db.models import FacetKind
from ...db.repository import Repository
from ..models.facet_covers import FacetCoverResponse

FACET_LIST_MAX: Final = 100_000
"""分类列表单页上限: 分类页「全部」按这个数一次取完 (前端 ``PAGE_SIZE_ALL`` 与之相同)."""


async def facet_covers(repo: Repository, kind: FacetKind, facet_ids: Sequence[int]) -> list[FacetCoverResponse]:
    covers = await repo.facet_covers(kind, facet_ids)
    return [
        FacetCoverResponse(
            facet_id=facet_id,
            metadata_id=c.metadata_id,
            number=c.number,
            poster_url=c.poster_url,
            mosaic_urls=list(c.mosaic_urls),
        )
        for facet_id, c in covers.items()
    ]
