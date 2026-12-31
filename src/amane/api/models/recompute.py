"""离线重算 (``RECOMPUTE``) 的接口模型."""

from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field

from ...handlers import RecomputePayload
from ...lineage.cast_changes import ChangeKind, Reason

__all__ = [
    "RecomputeAdoptRequest",
    "RecomputeAdoptResponse",
    "RecomputeResultDetail",
    "RecomputeResultItem",
    "RecomputeResultsResponse",
    "RecomputeRunItem",
    "RecomputeRunsResponse",
    "RecomputeStartRequest",
    "RecomputeStartResponse",
]


class RecomputeStartRequest(RecomputePayload):
    """发起离线重算 (字段同 ``RecomputePayload``)."""


class RecomputeStartResponse(BaseModel):
    task_id: int


class RecomputeRunItem(BaseModel):
    run_id: str
    scope: str
    params: dict[str, Any] = Field(default_factory=dict)
    state: Literal["running", "done", "interrupted", "failed"] | str
    total: int = 0
    done: int = 0
    counts: dict[str, int] = Field(
        default_factory=dict,
        description="状态计数 (same / differs / needs_model / failed / no_online_source), 差异按 field:<名>, 跳过的写操作按 blocked:<名>",
    )
    last_id: int | None = None
    task_id: int | None = None
    created_at: str
    finished_at: str | None = None


class RecomputeRunsResponse(BaseModel):
    items: list[RecomputeRunItem]


class RecomputeResultItem(BaseModel):
    run_id: str
    metadata_id: int
    number: str
    variant: str = ""
    status: Literal["same", "differs", "needs_model", "failed", "no_online_source"]
    changed_fields: list[str] = Field(default_factory=list)
    needs_model: list[str] = Field(default_factory=list, description="闸门记下的需要模型的步骤 (translate:title ...)")
    locked_fields: list[str] = Field(default_factory=list, description="候选与库里不同、但被锁定的字段")
    blocked_side_effects: list[str] = Field(default_factory=list)
    raw_only_sites: list[str] = Field(default_factory=list)
    sources_only_sites: list[str] = Field(default_factory=list)
    changed_sites: list[str] = Field(default_factory=list, description="两处都有、但内容不同的站 (沙盒用来源库的)")
    spelling_only: list[str] = Field(default_factory=list, description="差异里只是写法不同的字段 (match_key 相同)")
    digest: str | None = Field(default=None, description="可采用候选的摘要; 采用时回传, 与当前结果不等就拒绝")
    error: str | None = None
    created_at: str


class RecomputeResultsResponse(BaseModel):
    items: list[RecomputeResultItem]
    total: int


class CastPreviewListing(BaseModel):
    site: str
    written: str


class CastPreviewPage(BaseModel):
    site: str
    url: str | None = None


class CastPreviewCounter(BaseModel):
    site: str
    low: str | None = None
    high: str | None = None
    release: str | None = None
    neighbors: list[str] = Field(default_factory=list)


class CastPreviewBasis(BaseModel):
    listings: list[CastPreviewListing] = Field(default_factory=list)
    pages: list[CastPreviewPage] = Field(default_factory=list)
    counter: list[CastPreviewCounter] = Field(default_factory=list)


class CastPreviewItem(BaseModel):
    """(fork, Q336) 采用后演员表上一个人会怎么变、为什么 (``lineage.recompute.cast_preview``)."""

    change: ChangeKind
    person: str
    person_before: str | None = None
    actor_id: int | None = None
    reason: Reason
    reason_text: str = ""
    basis: CastPreviewBasis = Field(default_factory=CastPreviewBasis)


class RecomputeResultDetail(RecomputeResultItem):
    cast_changes: list[CastPreviewItem] = Field(
        default_factory=list, description="采用后演员表的变动与原因预览; 旧结果与演员没变的片为空"
    )
    detail: dict[str, dict[str, Any]] = Field(default_factory=dict, description="字段 -> {stored, candidate}")
    sites: dict[str, dict[str, Any]] = Field(
        default_factory=dict,
        description=(
            "站键 -> 这次算出的站状态: demoted (版次降级及原因) / identity (excluded / held / disputed 及维度) / "
            "rescue (兜底站结果) / rescue_adopted (是否被采用) / rescue_fields (它补上的字段) / same_number (同号多部片的挑片结果: "
            "picked / undecided / needs_rescrape: 跨站一致性判这个站选错了片, 离线只读缓存不能联网重取, 要定向重刮) / not_aggregated (有快照却没进聚合的原因, identity:* 或 stale:*); 没有特殊状态的站不出现"
        ),
    )
    rejudge_conflict: list[str] = Field(
        default_factory=list,
        description="身份重判冲突的原因 (非空: 这部片沿用了站与站之间核对得出的旧身份标记, 旧 NFO 证人标记照样作废; 结果没用到重判, 可以采用)",
    )
    voided_witness_marks: list[str] = Field(
        default_factory=list,
        description="旧证人标记已作废的站键: 以前用旧 NFO 当证人判出来的排除 / 搁置 (basis=file_witness; 用户手改锁判出的排除 basis=user_witness 不在此列), 只靠旧 NFO 判的离线重判时整条不算数; 冲突对象里还有网上的站的, 只去掉旧 NFO 这一项依据, 身份字段改取自这个站时照旧算重判冲突",
    )
    source_changes: dict[str, dict[str, str | None]] = Field(
        default_factory=dict,
        description="值没变、来源变了的字段 (库里记着旧 NFO, 重算后取自网上来源) -> {stored, candidate} 来源名; 采用后改记来源",
    )
    legacy_reviews: list[str] = Field(
        default_factory=list,
        description="库里还留着旧 NFO 判定行的字段 (非人工处理): 旧 NFO 不再参与判断, 采用后这些行结案",
    )
    edition_reviews: list[str] = Field(
        default_factory=list,
        description="该新增「版次待定」待审行而库里没有的字段: 文件片长与网上来源冲突, 采用后建行",
    )
    unmask_records: list[str] = Field(
        default_factory=list,
        description="打码字没有被库里的还原记录完整覆盖的字段 (标题 / 系列 / 简介): 采用后补记每一处的判定 (保留 / 待审)",
    )
    stale_hashes: list[str] = Field(
        default_factory=list,
        description="第二层记录里能改记成来源库某一份快照的哈希 (poster:unsourced / link:unsourced 为没认出来源、现在认得出的海报 / 链接与站内编号): 字段没变也算有差异, 采用后改记",
    )


class RecomputeAdoptRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")  # (fork) 写错键名回 422, 不按「没给」执行

    metadata_ids: list[int] = Field(min_length=1, max_length=2000)
    digests: dict[int, str] | None = Field(
        default=None,
        description="审过的候选摘要 (影片 id -> 结果项的 digest); 给出时与当前结果不等的拒绝采用并提示重算",
    )


class RecomputeAdoptResponse(BaseModel):
    submitted: int
    skipped: list[int] = Field(default_factory=list, description="没有「有差异」的当前结果的影片 id (没排任务)")
    stale: list[int] = Field(
        default_factory=list, description="审过之后又重算过、候选摘要对不上的影片 id (没排任务, 请重新审)"
    )
    task_ids: list[int] = Field(default_factory=list)


class RecomputeRescrapeRequest(BaseModel):
    run_id: str = Field(description="离线重算的运行编号")
    metadata_ids: list[int] | None = Field(
        default=None,
        max_length=5000,
        description="只提交这些影片 (必须是这次运行里标了「需要定向重刮」的); 不给 = 这次运行里标了的全部",
    )


class RecomputeRescrapeResponse(BaseModel):
    matched: int = Field(description="这次运行里标了「需要定向重刮」的影片数 (范围内)")
    submitted: int
    skipped: list[int] = Field(default_factory=list, description="影片已不存在、没排任务的影片 id")
    sites: dict[int, list[str]] = Field(default_factory=dict, description="影片 id -> 要重刮的站")
    task_ids: list[int] = Field(default_factory=list)
