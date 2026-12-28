from datetime import datetime
from typing import Any

from pydantic import BaseModel, ConfigDict, Field, field_validator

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


NAME_SEPARATORS = "、・･·,，/／;；|"
"""显示名里不许出现的分隔符: 复合类别名会按它们拆出别名, 新名含它们会让别名索引失真."""
MAX_NAME_LENGTH = 40


class GenreNameRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")  # (fork) 写错键名回 422, 不按「没给」执行

    zh_cn: str | None = Field(default=None, description="简中显示名; 空表示不覆盖")
    zh_tw: str | None = Field(default=None, description="繁中显示名; 空表示不覆盖")

    @field_validator("zh_cn", "zh_tw")
    @classmethod
    def _valid_name(cls, value: str | None) -> str | None:
        if value is None:
            return None
        name = value.strip()
        if len(name) > MAX_NAME_LENGTH:
            raise ValueError(f"显示名不能超过 {MAX_NAME_LENGTH} 个字符")
        if any(ch in NAME_SEPARATORS or not ch.isprintable() for ch in name):
            raise ValueError("显示名不能含分隔符 (、・·,/ 等) 或控制字符")
        return name


class GenreNameResponse(BaseModel):
    item: GenreItem
    renamed_tag: str | None = None
    """库里换了名字的标签 (旧名), 没有换为空."""
    changed_metadata: int = 0
    """库里被改写标签的影片数 (只改库, 不写 NFO)."""
    locked_skipped: int = 0
    """(fork) 用户锁住标签而没改的影片数 (在标签分类页「锁住未改」里)."""


class GenreReviewItem(BaseModel):
    source_name: str
    """库里落的名字 (翻译后); 判定按它记."""
    raw_names: list[str] = Field(default_factory=list)
    """它是从哪些原文翻出来的; 改判会一并写到这些原文上, 生效时按它们一并找影片."""
    film_count: int
    suggested_code: str | None = None
    suggested_name: str | None = None
    confidence: float
    reason: str
    origin: GenreMappingOrigin


class GenreReviewListResponse(BaseModel):
    items: list[GenreReviewItem]
    total: int


class LearnedGenreItem(BaseModel):
    """从 JavLibrary 作品页学到的隐藏类别 (类别页未列出, 内置表没有); 只读."""

    code: str
    name: str
    kind: GenreKind
    source: str = Field(description="来源站点, 目前只有 javlibrary")
    first_number: str = Field(description="首次见到它的影片番号")
    created_at: datetime


class LearnedGenreListResponse(BaseModel):
    items: list[LearnedGenreItem]
    total: int


class GenreMappingDeleted(BaseModel):
    source_name: str
    action: GenreMappingAction
    code: str | None = None
    keep_name: str | None = None


class GenreMappingDeleteResponse(BaseModel):
    removed: list[GenreMappingDeleted]
    """删掉的手动行 (删前的值)."""
    current_action: GenreMappingAction | None = None
    """删后这个写法的映射 (种子 / 规则); 都没有时为空, 下次遇到按未知标签处理."""
    current_code: str | None = None
    current_origin: GenreMappingOrigin | None = None


class GenreMappingRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")  # (fork) 写错键名回 422, 不按「没给」执行

    source_name: str = Field(min_length=1)
    action: GenreMappingAction = Field(description="map 映射到某类别 / keep 保留为独立分类 / attr 属性丢弃")
    code: str | None = Field(default=None, description="action 为 map 时的类别代码")
    keep_as: str | None = Field(
        default=None, description="action 为 keep 时并入哪个已有的保留组 (组的规范名); 空表示自成一组"
    )


class GenreChangeItem(BaseModel):
    """(fork) 分类映射 / 标签译名 / 类别显示名的一条修改记录."""

    id: int
    log: str
    actor: str
    source_name: str
    change: str
    before: dict[str, Any] | None
    after: dict[str, Any] | None
    created_at: datetime
