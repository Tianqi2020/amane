"""config.hot.json 直接复用 HotSettings dump, 不在此平行建模."""

from collections.abc import Iterable
from datetime import datetime
from enum import StrEnum
from typing import Any, Literal

from pydantic import BaseModel, Field, JsonValue

from ..net.errors import FailureReason

RECORD_VERSION: Literal[2] = 2
SECRETS_HOT_FILENAME = ".secrets.hot.json"
REDACTION_PLACEHOLDER = "***"


class CaptureReason(StrEnum):
    FAILURE = "failure"
    DEBUG_FLAG = "debug_flag"
    NONE = "none"


class RecordManifest(BaseModel):
    record_version: Literal[2] = RECORD_VERSION
    amane_version: str
    created_at: datetime
    task_id: int
    redacted: bool
    http_captured: bool
    capture_reason: CaptureReason


class TaskSnapshot(BaseModel):
    id: int
    type: str
    status: str
    payload: dict[str, Any] = Field(default_factory=dict)
    result: dict[str, Any] | None = None
    error: str | None = None
    priority: int = 0
    created_at: datetime | None = None
    started_at: datetime | None = None
    finished_at: datetime | None = None
    config_hot: str | None = None
    """(fork) 设置快照共用副本的编号 (见 ``shared_config.py``)."""


class TaskLogEntry(BaseModel):
    """与 WebSocket LOG 事件同形; ``context`` 是原日志里未映射到固定字段的键."""

    timestamp: str | None = None
    level: str
    source: str
    message: str
    context: dict[str, JsonValue] = Field(default_factory=dict)


class TaskLogPage(BaseModel):
    entries: list[TaskLogEntry] = Field(default_factory=list)
    truncated: bool = Field(default=False, description="``entries`` 之前还有未下发的行")


class SiteOutcomeKind(StrEnum):
    OK = "ok"
    FAILED = "failed"
    CACHE_HIT = "cache_hit"


class SiteOutcomeRecord(BaseModel):
    """由 Recorder.record_site_outcome 唯一写入."""

    site: str
    outcome: SiteOutcomeKind
    reason: FailureReason | None = None
    http_status: int | None = None
    """reason=http_error 时必有."""
    detail: str | None = None
    """展示用, 不解析."""
    detail_truncated: bool = False
    """结果里的 detail 是否被截断; 记录文件里始终是完整文本."""
    fallback_route: bool = False
    """兜底放行: 该站按番号前缀本应跳过, 因其它来源都没有可用结果才补查的."""


class OrganizeConflictReason(StrEnum):
    """整理未处理的原因."""

    target_exists = "target_exists"
    """目标路径已被另一个文件占用."""
    subtitle_target_exists = "subtitle_target_exists"
    """字幕目标路径已被另一个文件占用."""
    series_mismatch = "series_mismatch"
    """系列文件夹与条目系列不一致, 待人工确认."""
    duplicate = "duplicate"
    """库里已有同番号同版本的文件, 待人工确认."""
    version_mismatch = "version_mismatch"
    """(fork) 片源文件夹定的版本与文件名写的不一致, 待人工确认."""
    identity_unconfirmed = "identity_unconfirmed"
    """旧 NFO 与网上数据差别很大、或实际片长与标称片长不符, 视频是不是刮到的这部片没能确认, 待人工确认."""
    unresolved_reviews = "unresolved_reviews"
    """影片 / 演员 / 片商 / 封面等还有待审项 (落盘前确认), 处理完后放行; 说明里列出未决项的类别."""
    segments_pending = "segments_pending"
    """多段副本还有分段没刮削 (没挂上影片): 自动整理暂缓, 凑齐后自动补排; 手动整理不受限."""


class OrganizeConflict(BaseModel):
    """一条未落盘的整理项: 源路径 + 被占用的目标路径."""

    path: str
    target: str
    reason: OrganizeConflictReason
    detail: str = ""
    """补充说明; ``unresolved_reviews`` 时列出未决项的类别."""


OUTCOME_DETAIL_LIMIT = 200
"""任务结果里站点明细 `detail` 的截断长度; 完整文本只留在任务记录中."""


class TaskSummary(BaseModel):
    """只保留 task.json / http/ 无法直接表达的聚合信息."""

    eligible_sites: list[str] = Field(default_factory=list)
    """content_routes 下有资格的站点 (未必实际请求)."""
    sites_queried: list[str] = Field(default_factory=list)
    identity_unchecked_sites: list[str] = Field(default_factory=list)
    """演员刮削: 因性别未知而放行、页面没给作品番号 (未经身份核对) 的站点; 其头像与资料没有写入, 只留 raw 快照待审."""
    outcomes: dict[str, SiteOutcomeRecord] = Field(default_factory=dict)
    """key = cache_key; 仅 record_site_outcome 写入."""
    on_demand_triggers: dict[str, dict[str, int]] = Field(default_factory=dict)
    """按需抓取站 (``SiteConfig.on_demand``) 这次的触发情况: 站名 -> {触发原因: 次数}; 没触发记 ``not_triggered``, 因别的原因没请求记那个原因
    (一个任务就是一部片, 次数是 0 / 1; 批量统计时把各任务的字典相加)."""
    failed_sites: list[str] | None = None
    """仅 RECORD_VERSION 1 写入; 新记录留空, 读取时用于降级投影."""
    cache_hits: list[str] | None = None
    """仅 RECORD_VERSION 1 写入."""


class HttpExchangeMeta(BaseModel):
    seq: int
    site: str | None = None
    method: str
    url: str
    status: int | None = None
    error: str | None = None
    content_type: str | None = None
    body_file: str | None = None
    body_size: int | None = None
    """响应正文字节数 (正文未落盘时也记录)."""
    body_note: str | None = None
    """正文未保存的原因, 如「正文未保存（二进制）」."""
    elapsed_ms: int | None = None
    """真正发请求到收完的时间 (毫秒); 不含等并发名额 / 限速许可的 ``queue_ms``. 旧记录里它包含排队时间."""
    queue_ms: int | None = None
    """等并发名额与限速许可的时间 (毫秒); 旧记录与没有排队信息的调用为空."""
    exit: str | None = None
    """(fork) 这次请求走的出口名: 代理池里的名字, 或 ``direct`` / ``site`` (站点专用代理) / ``global`` (全局代理); 不含地址."""


def failed_site_reasons(failed_sites: Iterable[str], outcomes: Iterable[SiteOutcomeRecord]) -> dict[str, str]:
    """(fork, Q492) 失败站点各自的原因 (原因类别, HTTP 错误带状态码), 给任务结束时的汇总 WARNING 用."""
    by_site = {row.site: row for row in outcomes}
    reasons: dict[str, str] = {}
    for site in failed_sites:
        row = by_site.get(site)
        parts = [str(row.reason or ""), str(row.http_status or "")] if row is not None else []
        reasons[site] = " ".join(part for part in parts if part) or "unknown"
    return reasons
