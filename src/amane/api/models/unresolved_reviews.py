from datetime import datetime
from enum import StrEnum

from pydantic import BaseModel

from ...db.models import ImageReviewKind, ImageReviewResolution, ImageReviewStatus, UnresolvedKind


class UnresolvedItemResponse(BaseModel):
    kind: UnresolvedKind
    detail: str
    tab: str
    """处理入口: 审核页的标签键 (nfo / facetDedup / costars / unmask / images / unresolved)."""
    ref_id: int | None = None
    """对应审核行的 id, 跳转后定位到这一条."""
    subject: str | None = None


class UnresolvedFilm(BaseModel):
    metadata_id: int
    number: str
    title: str | None
    items: list[UnresolvedItemResponse]


class UnresolvedSummaryResponse(BaseModel):
    blocked_films: int
    """有未决项、整理时会被搁置的影片数."""
    ready_films: int
    """有媒体文件、没有未决项的影片数 (可以落盘)."""
    by_kind: dict[UnresolvedKind, int]
    """各类未决项影响的影片数."""
    gate_kinds: list[UnresolvedKind]
    """当前会挡落盘的类别 (全部减去 ``nfo.gate_disabled_kinds``); 汇总与列表只算这些."""


class UnresolvedListResponse(BaseModel):
    summary: UnresolvedSummaryResponse
    films: list[UnresolvedFilm]
    total: int


class ImageCandidate(BaseModel):
    url: str
    site: str
    role: str
    """``primary`` 主选封面 / ``other`` 别的站的封面 / ``local`` 本地已有的图 (url 是路径)."""
    width: int | None = None
    height: int | None = None
    distance: int | None = None
    """与主选封面的哈希距离 (0 ~ 64, 越大越不像)."""


class ImageReviewItem(BaseModel):
    id: int
    metadata_id: int
    number: str
    title: str | None
    kind: ImageReviewKind
    status: ImageReviewStatus
    resolution: ImageReviewResolution | None
    reason: str
    candidates: list[ImageCandidate]
    chosen_url: str | None
    note: str
    updated_at: datetime


class ImageReviewListResponse(BaseModel):
    items: list[ImageReviewItem]
    total: int


class ImageReviewAction(StrEnum):
    CHOOSE = "choose"
    """用选中的一张作封面 (封面字段随之锁定, 从旧封面裁出的海报一并清掉, 整理时从新封面重裁); 「与已有图片不同」里就是「用新图」."""
    KEEP = "keep"
    """保持现状 (封面和海报都不动), 结案; 「与已有图片不同」不适用, 要选「用新图」或「保留本地图」."""
    KEEP_LOCAL = "keep_local"
    """只用于「与已有图片不同」: 保留本地图, 整理这部片时按「保留已有图片」处理 (不替换本地图), 结案."""


class ImageReviewResolveRequest(BaseModel):
    action: ImageReviewAction
    url: str | None = None
    """``choose`` 时必填: 候选里的网址."""


class ImageReviewResolveResponse(BaseModel):
    id: int
    status: ImageReviewStatus
    resolution: ImageReviewResolution | None


class ActorFieldResolveResponse(BaseModel):
    id: int
    status: str
