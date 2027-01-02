from datetime import datetime
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

from ...db.models import FacetDedupSource, FacetDedupStatus, FacetKind
from ...utils.script_lang import NameScript


class FacetNameFilmItem(BaseModel):
    id: int
    """影片 id, 详情页用."""
    number: str
    sources: list[str]
    """给出这个写法的站点 (``local_nfo`` 是旧 NFO)."""
    exact: bool
    """True: 各站原始快照里逐字出现这个写法 (或会被别名规则 / 译名改写成它的原文); False: 来源退回该字段的主取值站."""


class FacetNameBrief(BaseModel):
    """列表里每个写法的概要: 文字 / 语言判断与各站来源计数 (不含影片明细, 明细点开才读)."""

    script: NameScript
    """文字 / 语言: 日文、简体、繁体、英文罗马字、汉字 (判不了) 等."""
    script_basis: str
    """上面这个判断的依据 (中文说明)."""
    total: int
    """用到这个写法的影片总数."""
    sources: dict[str, int]
    """精确来源: 站点 → 影片数."""
    inferred_sources: dict[str, int]
    """推断来源: 快照里找不到这个写法的影片退回字段的主取值站; 站点 → 影片数."""
    films: list[FacetNameFilmItem] = []
    """用到这个写法的前几部影片 (按番号, 界面直接列出并链到详情); 全部在「来源」里展开."""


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
    name_info: dict[str, FacetNameBrief] = Field(default_factory=dict)
    """待审项里每个写法的概要; 只有列表接口 (``with_sources`` 开着) 会带."""
    unverified_site: str | None = None
    """待审项的建议只靠这一个站的别名 / 另一艺名得出、没有别的佐证 (身份没核实) 时, 这个站的名字; 界面要醒目提示."""
    batch_hold: Literal["pruned", "variant", "studio", "id", "declined", "readings"] | None = None  # (fork)
    """大模型成组的待审项命中了原自动合并的护栏 (剔过成员 / 写法变体 / 片商冲突 / 系列编号冲突 / 与判过不同的组重叠): 不进「建议批量确认」, 逐条看."""


class FacetDedupReviewListResponse(BaseModel):
    items: list[FacetDedupReviewItem]
    total: int


class FacetDedupMergeRequest(BaseModel):
    canonical: str = Field(min_length=1, description="标准名: 组内某个写法, 或自己填的新名字")
    names: list[str] | None = Field(default=None, description="只合并组里的这几个写法; 空表示全组")
    reorganize: bool = Field(default=False, description="同步 NFO 后按模板整理受影响的文件 (会挪动文件夹)")
    confirm_unverified: bool = Field(
        default=False, description="待审项的 ``unverified_site`` 不为空 (建议没有别的来源核实) 时必须为 true, 否则 409"
    )


class FacetDedupManualMergeRequest(BaseModel):
    """(fork) 没有待审项时, 人工确认的一组写法直接合并并留一条审核记录 (``source=manual``, ``merged``): 依据写在 ``reason``, 审核页可撤销."""

    kind: FacetKind
    names: list[str] = Field(min_length=2, description="要合并的写法 (库里现存的实体名), 至少两个")
    canonical: str = Field(min_length=1, description="标准名: 组内某个写法, 或自己填的新名字")
    reason: str = Field(min_length=1, description="判定依据 (哪些来源、哪几部片), 记进审核记录")
    reorganize: bool = Field(default=False, description="同步 NFO 后按模板整理受影响的文件 (会挪动文件夹)")


class FacetDedupActionResponse(BaseModel):
    review: FacetDedupReviewItem
    sync_task_ids: list[int]
    """提交的 NFO 同步任务; 关了同步或没有受影响的影片时为空."""
    skipped: int = 0
    """撤销时, 因为名字已被别处再改过而没有改回的影片数."""
    restored: int = 0
    """撤销时, 改回合并前名字的影片数."""
    skipped_fields: list[str] = Field(default_factory=list)
    """演员撤销时, 合并改过、之后又被改过因此没有还原的资料字段名."""
    skipped_groups: list[str] = Field(default_factory=list)
    """演员撤销时, 整组没有还原的字段组 (``source_data``: provider_ids / raw / source_urls / image_urls 合并后被改过)."""
    name_conflicts: list[str] = Field(default_factory=list)
    """演员撤销时, 没能建回的被并演员名 (演员库里已有同名实体)."""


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


class FacetDedupBatchSuggestions(BaseModel):
    """「建议批量确认」: 大模型给过建议名、把握程度达到门槛的待审组."""

    threshold: float
    total: int
    items: list[FacetDedupReviewItem]
    """前 200 组; 一键确认只处理请求里点名的组, 界面点名的就是这里列出的."""


class FacetDedupBatchPick(BaseModel):
    """(fork) 用户在清单上看到的一组. 审核行 id 重新查重后会复用, 内容对得上才算同一组."""

    model_config = ConfigDict(extra="forbid")

    id: int
    names: list[str]
    suggested_canonical: str


class FacetDedupRejectRequest(BaseModel):
    """(fork) 驳回时带上看到的这组写法."""

    model_config = ConfigDict(extra="forbid")

    names: list[str] = Field(min_length=1)


class FacetDedupBatchConfirmRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")  # (fork) 写错键名回 422, 不按「没给」执行

    kind: FacetKind | None = Field(default=None, description="只处理这一类; 空表示全部分类")
    items: list[FacetDedupBatchPick] = Field(
        min_length=1,
        description="只确认这几组 (用户看到的建议批量确认项, 带写法与建议名); 仍一致且仍是建议批量确认项的才合并",
    )
    reorganize: bool = Field(default=False, description="同 merge: 同步 NFO 后按模板整理 (会挪动文件夹)")


class FacetDedupBatchConfirmResponse(BaseModel):
    merged: list[int]
    """已按建议名合并的审核行 id (每一行都可用 undo 单独撤销)."""
    failed: dict[int, str]
    """没有合并的审核行 id -> 原因 (名字已变、VR 固定写法冲突等), 留在待审里."""
    skipped: list[int] = Field(default_factory=list)
    """(fork) 请求里点名但没处理的审核行 id: 已处理过或不再是建议批量确认项."""
    sync_task_ids: list[int]
