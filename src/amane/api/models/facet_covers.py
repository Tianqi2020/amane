"""(fork) 分类浏览页海报模式的代表影片 (取法见 ``db/repos/facet_covers.py``)."""

from pydantic import BaseModel


class FacetCoverResponse(BaseModel):
    facet_id: int
    metadata_id: int
    number: str
    poster_url: str
