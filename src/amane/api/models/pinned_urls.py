"""(fork) 按指定网址刮削: 影片各站指定的详情页网址."""

from datetime import datetime

from pydantic import BaseModel, Field


class PinnedUrlItem(BaseModel):
    site: str
    url: str
    created_at: datetime
    updated_at: datetime
    in_use: bool
    """库里该站的快照取的就是这一页 (指定之后刮削过)."""


class PinnedUrlsResponse(BaseModel):
    items: list[PinnedUrlItem]
    pinnable_sites: list[str]
    """这部片的路由里能指定详情页的站 (路由顺序)."""


class PinnedUrlRequest(BaseModel):
    url: str = Field(min_length=1, max_length=2048)
