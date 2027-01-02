from datetime import datetime
from enum import StrEnum

from pydantic import BaseModel, Field

from ...db.models import IdentityResolution, IdentityReviewKind, IdentityReviewStatus, IdentityVerdict
from ...enums import MetadataField
from ...parsing import DurationGapKind


class IdentityNoteField(StrEnum):
    """(fork) 站级身份核对里不对应元数据字段的差异行 (说明这个站为什么存疑)."""

    FALLBACK_ROUTE = "fallback_route"
    RESCUE_UNVERIFIED = "rescue_unverified"


class IdentityDifference(BaseModel):
    """旧 NFO 与网上不一致的一项 (标题仅供参考); 带 ``site`` 的是站级身份核对的一项."""

    field: MetadataField | IdentityNoteField
    nfo: str | int | list[str] | None
    online: str | int | list[str] | None
    site: str | None = None
    """仅站级身份核对: 被排除的站. 此时 ``nfo`` 是主群 (多数来源) 的取值, ``online`` 是该站的取值."""


class IdentityDurationGap(BaseModel):
    """片长不符的细分说明 (只用于展示): 每个给了片长的站都只差一点、方向一致时, 文件可能含预告 / 特典 (更长) 或被剪短."""

    kind: DurationGapKind
    minutes: int
    """各站差距里最小的一个 (分钟)."""


class IdentityMgsEdition(BaseModel):
    """MGS 配信页的片长说明: DMM 只有 DVD 片长, 文件常是 MGS 配信版 (带特典, 更长). ``matched`` 为真 = 文件时长对上了 MGS 片长."""

    site: str
    """片长来自哪个来源: ``mgstage`` (现行页) 或 ``wayback_mgstage`` (网页存档里的旧页)."""
    runtime: int
    """MGS 配信页上的片长 (分钟)."""
    matched: bool
    base_runtime: int | None = None
    """(fork) 按片名写明的特典算出来对上的: 普通版片长; 这时 ``runtime`` 是普通版加特典."""
    bonus: int | None = None
    """(fork) MGS 片名写明的特典分钟数."""


class IdentityReviewItem(BaseModel):
    id: int
    media_file_id: int
    metadata_id: int
    kind: IdentityReviewKind
    """来源: 旧 NFO 身份核对, 或一份副本的片长不符; 同一个文件可以同时有两条."""
    number: str
    title: str | None
    path: str
    status: IdentityReviewStatus
    resolution: IdentityResolution | None
    verdict: IdentityVerdict | None
    """大模型的判定; 结案为 ``recheck_passed`` 的项为空 (旧结论不再冒充现状, 留在库里 ``prior_findings``)."""
    confidence: float | None
    """大模型给出的把握程度; 没有判断时为空."""
    reason: str
    """大模型的理由."""
    file_duration: float | None
    """视频文件的实际时长 (秒)."""
    difference_reasons: list[str]
    differences: list[IdentityDifference]
    duration_gap: IdentityDurationGap | None = None
    """仅片长不符: 文件时长对不上任何站、但差距都不大且方向一致时的细分说明; 其余为空."""
    mgs_edition: IdentityMgsEdition | None = None
    """片长不符的说明: 有 MGS 配信页片长时给出; ``matched`` 为真时文件就是 MGS 配信版 (这类不再待审, 结案的重审行上留着依据)."""
    updated_at: datetime


class IdentityReviewListResponse(BaseModel):
    items: list[IdentityReviewItem]
    total: int


class IdentityAction(StrEnum):
    SAME = "same"
    """只放行整理: 清掉待审, 库开了自动整理时提交整理; 不改变身份判定, 也不动库里的站点快照."""
    NFO = "nfo"
    """是旧 NFO 那部 (fork, 2026-12-19: 界面已不再提供; 只记录这次选择, 不再排除任何站; 放行整理同上)."""
    ONLINE = "online"
    """是网上那部: 扣着 / 被排除的站放行当支持方 (按站记指纹), 清掉「是旧 NFO 那部」的含义 (放行整理同上)."""
    REJUDGE = "rejudge"
    """按现规则重判: 把「只放行整理」放行过的旧 NFO 审核转回待确认, 下次刮削按现行规则重新判定 (判成同一部则清掉, 否则按本次内容留在待确认); 只对 ``kind=nfo`` 且 ``resolution=confirmed`` 的项有效, 转回待确认后排一次只刮削的缓存重刮 (不整理)."""
    UNDO = "undo"
    """撤销上面「是网上那部」的放行 (去掉站点上的放行记录, 待审回到待确认); 只对已选过「是网上那部」的项有效."""


class IdentityResolveRequest(BaseModel):
    action: IdentityAction
    note: str | None = Field(default=None, max_length=500)
    """用户的说明 (例如确认时的原话), 和这次选择一起记进第二层; 空则按动作写默认说明."""
    decided_by: str | None = Field(default=None, max_length=100, pattern=r"^(ui|api|thread:\S.*)$")
    """不采用 (保留给旧客户端): 第二层 ``decided_by`` 由服务端按请求头判定 (``amane.operator_context``)."""


class IdentityResolveResponse(BaseModel):
    review: IdentityReviewItem
    organize_task_ids: list[int]
    """只有「只放行整理」在库开了自动整理时才为该文件入队整理任务; 「是网上那部」「是旧 NFO 那部」不排整理."""
    organize_ready: bool = False
    """「是网上那部」「是旧 NFO 那部」已确认: 界面提示「已确认, 可以去整理」(整理只由用户本人发起, 且要等随后自动排的重刮写完新值)."""
    rescrape_task_ids: list[int] = Field(default_factory=list)
    """「是旧 NFO 那部」「是网上那部」「撤销」「按现规则重判」顺带排的缓存重刮 (只刮削, 不整理); 其余动作为空."""
