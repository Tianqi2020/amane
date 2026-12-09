from pydantic import BaseModel, Field

from ...enums import GenreMappingAction, GenreMappingOrigin
from ...parsing.genre_canon import GenreKind


class GenreItem(BaseModel):
    code: str
    group: str
    kind: GenreKind
    ja: str
    jl_zh: str
    """JavLibrary 的简中名 (机翻, 仅供对照)."""
    en: str
    builtin_zh_cn: str
    builtin_zh_tw: str
    zh_cn: str
    """当前生效的简中显示名 (界面改名优先于内置值)."""
    zh_tw: str
    overridden: bool
    """界面改过任一显示名."""


class GenreCatalogResponse(BaseModel):
    items: list[GenreItem]


class GenreNameRequest(BaseModel):
    zh_cn: str | None = Field(default=None, description="简中显示名; 空表示不覆盖")
    zh_tw: str | None = Field(default=None, description="繁中显示名; 空表示不覆盖")


class GenreNameResponse(BaseModel):
    item: GenreItem
    renamed_tag: str | None = None
    """库里换了名字的标签 (旧名), 没有换为空."""
    changed_metadata: int = 0
    """库里被改写标签的影片数 (只改库, 不写 NFO)."""


class GenreReviewItem(BaseModel):
    source_name: str
    film_count: int
    suggested_code: str | None = None
    suggested_name: str | None = None
    confidence: float
    reason: str
    origin: GenreMappingOrigin


class GenreReviewListResponse(BaseModel):
    items: list[GenreReviewItem]
    total: int


class GenreMappingRequest(BaseModel):
    source_name: str = Field(min_length=1)
    action: GenreMappingAction = Field(description="map 映射到某类别 / keep 保留为独立分类 / attr 属性丢弃")
    code: str | None = Field(default=None, description="action 为 map 时的类别代码")
