"""成果清单 (第三层, ``outputs.db``) 的接口模型."""

from pydantic import BaseModel, Field

from ...handlers import OutputsCheckResult, OutputsStaleCheckResult

__all__ = [
    "OutputItem",
    "OutputsCheckRequest",
    "OutputsCheckResponse",
    "OutputsLastCheck",
    "OutputsLastStaleCheck",
    "OutputsLibraryCount",
    "OutputsListResponse",
    "OutputsStaleCheckRequest",
    "OutputsStaleCheckResponse",
    "OutputsStaleItem",
    "OutputsStaleListResponse",
    "OutputsSummaryResponse",
]


class OutputItem(BaseModel):
    id: int
    at: str = Field(description="写入时间 (UTC ISO, 毫秒)")
    path: str = Field(description="规范化的绝对路径")
    library_id: int | None = None
    library_root: str | None = None
    kind: str = Field(
        description="nfo / poster / fanart / thumb / extrafanart / actor_image / trailer / subtitle / video / link / strm / other"
    )
    action: str = Field(description="create / replace / move_in / move_out / remove / undone")
    from_path: str | None = None
    to_path: str | None = None
    metadata_id: int | None = None
    media_file_id: int | None = None
    number: str | None = None
    task_id: int | None = Field(default=None, description="写盘时的任务号")
    code_version: str
    test_mode: bool = Field(description="写盘时测试模式是否开着")
    journal_seq: int | None = Field(default=None, description="测试模式账本里对应的序号")
    entry: str | None = Field(default=None, description="写出时的形态: file / link / dir")
    size: int | None = None
    mtime_ns: int | None = None
    sha256: str | None = Field(default=None, description="文件不超过 64MB 才有")
    link_target: str | None = None
    has_content: bool = Field(description="清单里存了原文 (NFO / strm / 字幕), 核对时据此给差异摘要")
    note: str | None = None
    superseded_by: int | None = Field(default=None, description="取代它的新行 id; 空表示当前行")
    superseded_at: str | None = None
    check_status: str | None = Field(
        default=None, description="最近一次核对: ok / missing / modified / replaced / unreadable; 空表示没核对过"
    )
    checked_at: str | None = None
    check_task_id: int | None = None
    check_detail: str | None = Field(default=None, description="核对说明; NFO 被改时是差异摘要")
    stale_status: str | None = Field(
        default=None,
        description="NFO 过期检查: current / stale_values / stale_settings / sources_changed_only / no_basis / metadata_gone / lineage_unavailable; 空表示没检查过",
    )
    stale_fields: str | None = Field(default=None, description="值变了的 NFO 字段 (JSON 数组文本)")
    stale_checked_at: str | None = None
    has_basis: bool = Field(default=False, description="这一行记了写出时的依据 (NFO)")


class OutputsListResponse(BaseModel):
    items: list[OutputItem]
    total: int
    offset: int
    limit: int


class OutputsLibraryCount(BaseModel):
    library_id: int | None = None
    library_root: str | None = None
    count: int


class OutputsLastCheck(BaseModel):
    task_id: int
    finished_at: str | None = None
    result: OutputsCheckResult


class OutputsLastStaleCheck(BaseModel):
    task_id: int
    finished_at: str | None = None
    result: OutputsStaleCheckResult


class OutputsSummaryResponse(BaseModel):
    enabled: bool
    current: int = Field(description="当前行条数 (每个路径一条)")
    total: int = Field(description="全部行条数 (含被取代的历史行)")
    present: int = Field(description="当前行里清单认为路径上应有东西的条数 (create / replace / move_in)")
    by_action: dict[str, int] = Field(default_factory=dict)
    by_kind: dict[str, int] = Field(default_factory=dict)
    by_library: list[OutputsLibraryCount] = Field(default_factory=list)
    last_at: str | None = None
    unrecorded: int = Field(description="有这么多次写盘没记进清单 (清单库写不进去时记 ERROR 日志并计数, 写盘照常完成)")
    unrecorded_since_check: int = Field(
        description="上次全库核对以来新增的「没记进清单」次数 (只核对一部片 / 一个库 / 一种成果的核对不清零; 没做过全库核对时等于 unrecorded); 核对时的累计数记在核对结果里"
    )
    check_counts: dict[str, int] = Field(default_factory=dict, description="当前行按最近一次核对状态的条数")
    last_check: OutputsLastCheck | None = None
    stale_counts: dict[str, int] = Field(default_factory=dict, description="NFO 当前行按最近一次过期检查状态的条数")
    last_stale_check: OutputsLastStaleCheck | None = None


class OutputsCheckRequest(BaseModel):
    library_id: int | None = Field(default=None, description="只核对这个库")
    metadata_id: int | None = Field(default=None, description="只核对这部片")
    kind: str | None = Field(default=None, description="只核对这种成果")
    max_per_second: int = Field(default=20, ge=1, le=200, description="读 NAS 的限速: 每秒最多读这么多个文件")


class OutputsCheckResponse(BaseModel):
    task_id: int


class OutputsStaleCheckRequest(BaseModel):
    library_id: int | None = Field(default=None, description="只检查这个库")
    metadata_id: int | None = Field(default=None, description="只检查这部片")


class OutputsStaleCheckResponse(BaseModel):
    task_id: int


class OutputsStaleItem(BaseModel):
    id: int = Field(description="清单行 id")
    path: str
    library_id: int | None = None
    metadata_id: int | None = None
    number: str | None = None
    status: str | None = Field(default=None, description="过期检查状态; 空表示还没检查过 (status=unchecked 时)")
    changed_fields: list[str] = Field(default_factory=list)
    detail: str | None = None
    checked_at: str | None = None


class OutputsStaleListResponse(BaseModel):
    items: list[OutputsStaleItem]
    total: int
    offset: int
    limit: int
