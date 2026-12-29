"""(fork) 分类浏览页海报模式的代表影片 (取法见 ``db/repos/facet_covers.py``)."""

from pydantic import BaseModel


class FacetCoverResponse(BaseModel):
    facet_id: int
    metadata_id: int
    number: str
    poster_url: str
    #: 只有系列且凑得齐 4 部时非空: 最新 4 部的海报, 新的在前, 页面按设置拼成 2x2.
    mosaic_urls: list[str] = []
