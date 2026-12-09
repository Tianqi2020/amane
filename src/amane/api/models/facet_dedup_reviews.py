from datetime import datetime

from pydantic import BaseModel, Field

from ...db.models import FacetDedupSource, FacetDedupStatus, FacetKind


class FacetDedupReviewItem(BaseModel):
    id: int
    kind: FacetKind
    names: list[str]
    """组里的各种写法."""
    counts: dict[str, int]
    """各写法当时的影片数."""
    suggested_canonical: str | None
    confidence: float | None
    """大模型给出的把握程度; 规则与比对键给出的没有."""
    reason: str
    source: FacetDedupSource
    status: FacetDedupStatus
    decided_canonical: str | None
    """合并后的标准名."""
    merged_names: list[str]
    """合并时被并掉的写法; 未合并为空."""
    created_at: datetime
    decided_at: datetime | None


class FacetDedupReviewListResponse(BaseModel):
    items: list[FacetDedupReviewItem]
    total: int


class FacetDedupMergeRequest(BaseModel):
    canonical: str = Field(min_length=1, description="标准名: 组内某个写法, 或自己填的新名字")
    names: list[str] | None = Field(default=None, description="只合并组里的这几个写法; 空表示全组")
    reorganize: bool = Field(default=False, description="同步 NFO 后按模板整理受影响的文件 (会挪动文件夹)")


class FacetDedupActionResponse(BaseModel):
    review: FacetDedupReviewItem
    sync_task_ids: list[int]
    """提交的 NFO 同步任务; 关了同步或没有受影响的影片时为空."""
    skipped: int = 0
    """撤销时, 因为名字已被别处再改过而没有改回的影片数."""
    restored: int = 0
    """撤销时, 改回合并前名字的影片数."""


class FacetNameFilmItem(BaseModel):
    id: int
    """影片 id, 详情页用."""
    number: str
    sources: list[str]
    """给出这个写法的站点 (``local_nfo`` 是旧 NFO)."""
    exact: bool
    """True: 各站原始快照里逐字出现这个写法 (或会被别名规则 / 译名改写成它的原文); False: 来源退回该字段的主取值站."""


class FacetNameSourcesItem(BaseModel):
    total: int
    """用到这个写法的影片总数."""
    sources: dict[str, int]
    """精确来源: 站点 → 影片数 (一部影片可由多个站点给出, 总和可大于影片数)."""
    inferred_sources: dict[str, int]
    """推断来源: 快照里都找不到这个写法的影片, 只知道该字段的主取值站; 站点 → 影片数."""
    films: list[FacetNameFilmItem]
    """前若干部影片 (按番号), 条数有上限."""


class FacetDedupSourcesResponse(BaseModel):
    names: dict[str, FacetNameSourcesItem]
    """各写法的来源; 按当前库里的实体现算, 已合并的组里被并掉的写法不再有影片, 全为空."""
