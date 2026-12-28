"""(fork) 片库「系列」页签的一行 (取法见 ``db/repos/series_shelf.py``)."""

from pydantic import BaseModel, Field


class SeriesShelfItem(BaseModel):
    id: int
    name: str
    is_favorite: bool
    count: int = Field(description="片库里这个系列的影片数")
    total_works: int | None = Field(description="系列补全页上的正片总数; 没有补全数据时为空")
    owned_works: int | None = Field(description="total_works 里拥有的部数 (限定版与正片合算 1); 同时给或同时为空")
    release_first: str | None = Field(description="最早一部的发行日 (YYYY-MM-DD)")
    release_last: str | None = Field(description="最新一部的发行日 (YYYY-MM-DD)")
    studio: str | None = Field(description="这个系列里影片最多的制作商")
    latest_id: int | None = Field(description="最新一部的影片 id")
    latest_number: str | None = Field(description="最新一部的番号")


class SeriesShelfListResponse(BaseModel):
    items: list[SeriesShelfItem]
    total: int
