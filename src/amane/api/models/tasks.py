from datetime import datetime
from enum import StrEnum
from typing import Annotated, Literal, Self

from fastapi import HTTPException
from pydantic import BaseModel, ConfigDict, Field, TypeAdapter, field_validator, model_validator

from ...db import MediaFile, Repository, TaskStatus, TaskType
from ...db.embeddings import EmbeddingKind
from ...db.models import (  # (fork)
    RESULT_ERROR_KIND_KEY,
    RESULT_REDO_KEY,
    RESULT_RETRIED_BY_KEY,
    Task,
    TaskErrorKind,
    is_cancel_error,
)
from ...error_text import DETAIL_KEY as ERROR_DETAIL_KEY  # (fork)
from ...handlers import (
    ActorDupMergePayload,
    ActorDupMergeResult,
    ActorOverviewTranslatePayload,
    ActorOverviewTranslateResult,
    ActorPushPayload,
    ActorPushResult,
    ActorRefreshPayload,  # (fork)
    ActorScrapeResult,
    CacheKind,
    CleanupPayload,
    CleanupResult,
    Cloud115ApplyResult,  # (fork)
    Cloud115ScanResult,  # (fork)
    CompilationSyncResult,  # (fork)
    DeletePayload,
    DeleteResult,
    DiscardDataPackResult,
    DiscardMovieNfoResult,
    DiscardRestoreResult,
    DiscardResult,
    FacetDedupPayload,
    FacetDedupResult,
    FacetNamesSyncPayload,
    FacetNamesSyncResult,
    FileMarksTaskResult,  # (fork)
    ForumSearchResult,  # (fork)
    GenreCanonicalizePayload,
    GenreCanonicalizeResult,
    JavlibrarySyncResult,  # (fork)
    JavlibraryWantResult,  # (fork)
    LegacyCleanupPayload,
    LegacyCleanupResult,
    LineageBackfillResult,
    NameLocalizeResult,  # (fork)
    NfoFieldSyncResult,
    NfoTagRepairPayload,
    NfoTagRepairResult,
    OrganizePayload,
    OrganizeResult,
    OutputsCheckResult,
    OutputsStaleCheckResult,
    PerformerFlagRecomputeResult,  # (fork)
    PerformerFlagSyncResult,  # (fork)
    PosterUpscalePayload,
    PosterUpscaleResult,
    R18ImportPayload,
    R18ImportResult,
    R18RollbackPayload,  # (fork)
    R18RollbackResult,  # (fork)
    RecomputeResult,
    RefreshPayload,
    RefreshResult,
    RescrapePayload,
    RescrapeResult,
    ReviewRejudgeResult,  # (fork)
    ScanInvalidPayload,
    ScanInvalidResult,
    ScrapePart,
    ScrapePayload,
    ScrapeResult,
    SemanticBenchmarkResult,
    SemanticIndexResult,
    SeriesRefreshPayload,
    SeriesRefreshResult,
    SourceGapScanResult,
    SourcesBackfillResult,
    SourcesPagesCheckResult,
    TagTranslateLeftoverPayload,
    TagTranslateLeftoverResult,
    TagTranslationRepairPayload,
    TagTranslationRepairResult,
    TestModeUndoResult,
    TranscodeReplaceResult,  # (fork)
    UpscalePayload,
    UpscaleResult,
    VideoInfoBackfillPayload,
    VideoInfoBackfillResult,
)
from ...handlers.scrape_parts import clean_site_names
from ...parsing import ContentType, infer_content_type, parse_file_info
from ...task_warnings import RESULT_KEY as RESULT_WARNINGS_KEY
from ...task_warnings import TaskWarning  # (fork)
from ...transient import RESULT_KEY as RESULT_TRANSIENT_KEY


def task_retried_by(task: Task) -> int | None:  # (fork)
    """失败任务已由哪个新任务重试 (读 ``result`` 里的内部标记); 没有则 ``None``."""
    value = (task.result or {}).get(RESULT_RETRIED_BY_KEY)
    return value if isinstance(value, int) and not isinstance(value, bool) else None


def task_error_kind(task: Task) -> TaskErrorKind | None:  # (fork)
    """失败原因类别 (读 ``result`` 里的内部标记); 没有或不认识返回 ``None``."""
    value = (task.result or {}).get(RESULT_ERROR_KIND_KEY)
    try:
        return TaskErrorKind(value) if isinstance(value, str) else None
    except ValueError:
        return None


class TaskChildStatusCounts(BaseModel):
    """直接后继按状态计数. 各字段之和等于 child_count."""

    queued: int = 0
    running: int = 0
    done: int = 0
    failed: int = 0
    cancelled: int = 0  # (fork)
    """已取消的 (库里是 failed + 取消文案), 不计入 failed."""


TaskResultPayload = Annotated[
    RefreshResult
    | OrganizeResult
    | ScanInvalidResult
    | DeleteResult
    | LegacyCleanupResult
    | ScrapeResult
    | CleanupResult
    | UpscaleResult
    | R18ImportResult
    | R18RollbackResult  # (fork)
    | ActorScrapeResult
    | ActorPushResult
    | ActorOverviewTranslateResult
    | RescrapeResult
    | SemanticIndexResult
    | SemanticBenchmarkResult
    | SeriesRefreshResult
    | PosterUpscaleResult
    | TestModeUndoResult
    | DiscardResult
    | DiscardRestoreResult
    | DiscardMovieNfoResult
    | DiscardDataPackResult
    | SourcesBackfillResult
    | LineageBackfillResult
    | SourceGapScanResult  # (fork)
    | SourcesPagesCheckResult
    | OutputsCheckResult
    | RecomputeResult  # (fork)
    | OutputsStaleCheckResult  # (fork)
    | NameLocalizeResult  # (fork)
    | FacetDedupResult
    | FacetNamesSyncResult
    | ActorDupMergeResult
    | PerformerFlagSyncResult  # (fork)
    | CompilationSyncResult  # (fork)
    | PerformerFlagRecomputeResult  # (fork)
    | ReviewRejudgeResult  # (fork)
    | JavlibrarySyncResult  # (fork)
    | JavlibraryWantResult  # (fork)
    | ForumSearchResult  # (fork)
    | Cloud115ScanResult  # (fork)
    | Cloud115ApplyResult  # (fork)
    | TranscodeReplaceResult  # (fork)
    | NfoFieldSyncResult
    | FileMarksTaskResult  # (fork)
    | NfoTagRepairResult
    | GenreCanonicalizeResult
    | VideoInfoBackfillResult
    | TagTranslationRepairResult
    | TagTranslateLeftoverResult,
    Field(discriminator="type"),
]
"""任务结果按任务类型判别; 各成员自带 `type` 字面量, 前端据此收窄."""

_RESULT_ADAPTER: TypeAdapter[TaskResultPayload] = TypeAdapter(TaskResultPayload)


class TaskListItem(BaseModel):
    """列表与树: 不含 payload 与 result 等重字段, 展开时再取详情."""

    id: int
    type: TaskType
    status: TaskStatus
    cancelled: bool = False  # (fork)
    """取消的任务 (用户或系统, 库里是 failed + 取消文案): 界面显示「已取消」, 不当失败."""
    title: str | None = None
    """scrape / discard→番号, actor_scrape→演员名, refresh/organize/trash→库名."""
    error: str | None = None
    retries: int = 0
    priority: int = 0
    root_task_id: int | None = None
    """根任务指向自己; 裸任务为 None. 前端据此判断是否顶级节点."""
    child_count: int = 0
    """TaskLink 出边数. 树节点是否可展开看这个."""
    child_status: TaskChildStatusCounts = Field(default_factory=TaskChildStatusCounts)
    """折叠节点据此标失败/运行数, 不必展开整层."""
    pending_descendants: int = 0
    """仍排队/运行中的后裔数 (含多层). 仅对已完成/失败的任务计算, 其余为 0;
    大于 0 时「清除」会跳过该任务."""
    failed_descendants: int = 0
    """失败的后裔数 (含多层); 计算范围同 pending_descendants. 大于 0 且没有一并清除时「清除」会跳过该任务."""
    translation_failed: bool = False
    """刮削任务: 翻译服务出错、有字段仍是原文 (详情的结果里列出字段与原因)."""
    rescue_failed: bool = False  # (fork)
    """刮削任务: 兜底来源请求失败的 (``rescue_failures`` 里还有这个任务记的、未解决的行); 详情的结果里列出站与原因."""
    translation_failed_descendants: int = 0
    """翻译失败的后裔刮削任务数 (含多层); 计算范围同 pending_descendants."""
    retry_attempt: int = 0  # (fork)
    """排队中的自动再试是第几次 (0 = 不是自动再试); 原因在 ``error`` 里."""
    retry_at: datetime | None = None  # (fork)
    """自动再试最早什么时候开始."""
    warning_count: int = 0  # (fork)
    """「完成但有问题」的条数合计 (详情的 ``warnings`` 列出步骤、对象、原因)."""
    redo_available: bool = False  # (fork)
    """做完但有几项没做成, 可以「重做失败项」."""
    retried_by: int | None = None  # (fork)
    """失败任务已被哪个新任务重试 (新任务 id); 带它的失败任务不计入请求组的失败数."""
    error_kind: TaskErrorKind | None = None  # (fork)
    """失败原因类别; ``target_missing`` = 对象已不存在, 重试必然再失败 (不给重试按钮, 批量重试跳过)."""
    created_at: datetime | None = None
    started_at: datetime | None = None
    finished_at: datetime | None = None

    @model_validator(mode="after")
    def _mark_cancelled(self) -> Self:  # (fork)
        self.cancelled = self.status is TaskStatus.FAILED and is_cancel_error(self.error)
        return self


class TaskChildItem(TaskListItem):
    link_key: str
    """父节点内后继语义键 (如 scrape:{media_file_id})."""


class TaskRescueFailure(BaseModel):
    """(fork) 刮削任务记下的、还没解决的兜底来源失败行 (任务详情用)."""

    site: str
    reason: str | None = None
    permanent: bool = False
    """固定失败 (重试也不会变好, 不自动重试, 可在任务上手动重试); 否则是暂时失败, 按退避自动重试."""
    retries: int = 0
    next_retry_at: datetime | None = None
    """暂时失败的下次自动重试时刻; 固定失败 / 次数用完 / 没开自动补抓时为空."""


class TaskResponse(TaskListItem):
    """详情: 额外带 payload 与按类型的 result."""

    payload: dict = Field(default_factory=dict)
    result: TaskResultPayload | None = None
    rescue_failures: list[TaskRescueFailure] = Field(default_factory=list)  # (fork)
    """这个任务记下的未解决兜底来源失败行 (只在详情里给); 固定失败与暂时失败分开标, 暂时失败带下次自动重试时间."""
    error_detail: str | None = None  # (fork)
    """报错的程序原文 (``error`` 是给人看的一句话时才有)."""
    warnings: list[TaskWarning] = Field(default_factory=list)  # (fork)
    """任务做完了但有问题的步骤 (只在详情里给)."""
    llm_fallbacks: str = ""  # (fork)
    """途中换过备用型号时的一句说明 (只在详情里给)."""

    @field_validator("result", mode="before")
    @classmethod
    def _validated_result(cls, value: object) -> object:
        """结果按判别联合校验; 旧行与坏数据读不出来时置空, 不做迁移."""
        if value is None or isinstance(value, BaseModel):
            return value
        if isinstance(value, dict):  # (fork) 任务页的内部标记键不属于结果载荷
            internal = (
                RESULT_ERROR_KIND_KEY,
                RESULT_RETRIED_BY_KEY,
                RESULT_WARNINGS_KEY,
                RESULT_TRANSIENT_KEY,
                RESULT_REDO_KEY,
                ERROR_DETAIL_KEY,
            )
            value = {k: v for k, v in value.items() if k not in internal}
            if not value:
                return None
        try:
            return _RESULT_ADAPTER.validate_python(value)
        except ValueError:
            return None


class TaskListResponse(BaseModel):
    items: list[TaskListItem]
    total: int


class TaskChildListResponse(BaseModel):
    items: list[TaskChildItem]
    total: int
    """不受本页 limit/offset 截断."""


class TaskBatchAction(StrEnum):
    CANCEL = "cancel"
    DELETE = "delete"
    RETRY = "retry"


class TaskCancelBy(StrEnum):  # (fork)
    USER = "user"
    SYSTEM = "system"


class TaskBatchRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")  # (fork) 写错键名回 422: 漏掉 task_ids 不能变成「全部任务」

    action: TaskBatchAction
    task_ids: list[int] | None = Field(default=None, min_length=1, max_length=1000)
    """按 ID 操作; 与 status/type 互斥."""
    status: list[TaskStatus] | None = Field(default=None, min_length=1)
    """与列表查询同形; 未传则不限. 与 task_ids 互斥."""
    type: list[TaskType] | None = Field(default=None, min_length=1)
    """与列表查询同形; 未传则不限. 与 task_ids 互斥."""
    by: TaskCancelBy | None = None  # (fork)
    """仅 cancel: 谁取消的. ``user`` 记「已由用户取消」; ``system`` 记「已由系统取消（reason）」. 不传时按请求头判: 界面请求算 ``user``, 其余算 ``system``."""
    reason: str | None = Field(default=None, max_length=100)  # (fork)
    """仅 cancel 且 ``by=system``: 取消原因 (短文本), 写进错误文案."""
    group_id: int | None = None  # (fork)
    """与 status/type 同为筛选条件, 只动这个请求分组里的任务 (任务页按请求取消); 与 task_ids 互斥."""
    seen_ids: list[int] | None = None  # (fork)
    """按 status/type 筛选时必填 (``GET /tasks/batch/scope`` 当时给的): 只动这些里仍符合条件的, 之后新进的不动."""
    include_descendants: bool = False  # (fork)
    """仅 cancel 且按 task_ids: 连同这些任务排队 / 运行中的后续任务 (整理、演员资料等) 一起取消 (任务页按影片勾选取消)."""

    @model_validator(mode="after")
    def _exclusive_scope(self) -> Self:
        if self.task_ids is None and self.status is None and self.type is None and self.group_id is None:  # (fork)
            raise ValueError("要指定范围: task_ids, 或 status / type / group_id; 什么都不给不按「全部任务」执行")
        if self.task_ids is not None and (self.status is not None or self.type is not None):
            raise ValueError("指定了任务就不能再按状态或类型筛选")
        if self.task_ids is not None and self.group_id is not None:  # (fork)
            raise ValueError("指定了任务就不能再指定任务组")
        if self.task_ids is not None and self.seen_ids is not None:  # (fork)
            raise ValueError("指定了任务就不用再给 seen_ids")
        if self.include_descendants and (self.action != TaskBatchAction.CANCEL or self.task_ids is None):  # (fork)
            raise ValueError("连子任务一起取消, 只能用于逐个指定任务时")
        return self


class TaskBatchScope(BaseModel):
    """(fork) 按筛选批量操作现在会涉及的任务."""

    ids: list[int]


class TaskBatchResponse(BaseModel):
    affected: int = 0
    skipped: int = 0
    """未处理的总数 = skipped_status + 三类「后续任务」跳过 + skipped_retained (delete 时); retry 时另含 skipped_permanent 与 skipped_unreviewed."""
    skipped_status: int = 0
    """状态不适用该操作 (如删除排队中的任务)."""
    skipped_pending_descendants: int = 0
    """仅 delete: 还有排队/运行中的后续任务, 为保住链根而跳过."""
    skipped_failed_descendants: int = 0
    """仅 delete: 后续任务有失败且本次没一起清除, 为保住链根而跳过."""
    skipped_other_descendants: int = 0
    """仅 delete: 后续任务都已完成, 但不在本次清除范围内 (如被保留的刮削类任务、别的任务共享), 为保住链根而跳过; 不算失败."""
    skipped_retained: int = 0
    """仅 delete: 来源库启用前的刮削类任务记录暂时保留 (补全来源库要用各站结果补抓取时间; 补全做过后不再保留), 批量删除时留下."""
    skipped_translation_failed: int = 0  # (fork)
    """仅 delete (按筛选批量): 翻译失败 (影片仍是原文) 的刮削任务留下, 已含在 skipped 里; 补译成功后它不再算失败, 才可清."""
    note: str | None = None
    """有刮削类任务被保留, 或 (fork) 记录还有没做完的跟进任务时的说明."""
    skipped_permanent: int = 0  # (fork)
    """仅 retry: 对象已不存在 (``error_kind=target_missing``) 的失败任务, 重试必然再失败, 已跳过; 已含在 skipped 里."""
    skipped_unreviewed: int = 0  # (fork, R-94)
    """仅 retry: 没记提交时看到的清单的 115 整理任务, 不许重试, 已跳过; 已含在 skipped 里. 全是这种时回 409."""
    missing: int = 0
    submitted: int = 0
    task_ids: list[int] = Field(default_factory=list)
    """retry 新建任务的 id; 其它 action 为空."""


class TaskWorkerResponse(BaseModel):
    paused: bool
    held_types: list[TaskType] = Field(default_factory=list, description="被挡住 (不认领) 的任务类型")
    paused_by: str | None = Field(default=None, description="(fork) 按下暂停的是谁: user / system; 重启后保留")
    paused_at: datetime | None = Field(default=None, description="(fork) 什么时候暂停的")


class TaskWorkerHoldRequest(BaseModel):
    types: list[TaskType] = Field(min_length=1, description="要挡住 / 放行的任务类型")


class TaskResumeStatus(BaseModel):
    """启动时发现上次没做完的任务, worker 暂停等用户决定; ``pending`` 为假时其余字段为 0."""

    pending: bool
    scrape: int = 0
    organize: int = 0
    actor_scrape: int = 0
    refresh: int = 0
    others: dict[TaskType, int] = Field(default_factory=dict, description="一起停着的其它类型各几个")
    root_task_ids: list[int] = Field(default_factory=list, description="涉及的根任务 id (升序)")


class TaskResumeRequest(BaseModel):
    action: Literal["continue", "restart", "discard"] = Field(
        description="continue: 接着跑; restart: 取消未完成任务, 未整理落盘的影片重新刮削; discard: 全部取消"
    )


class TaskResumeResponse(BaseModel):
    action: Literal["continue", "restart", "discard"]
    cancelled: int = 0
    resubmitted_scrapes: int = 0
    resubmitted_refreshes: int = 0
    resubmitted_organizes: int = Field(
        default=0, description="无法改成重刮的整理 (审核页 / 手动提交、按目录或整库) 原样重提的条数"
    )
    kept_organized: int = Field(default=0, description="已整理落盘而没有重刮的影片数")


class ScrapeRequest(BaseModel):
    number: str | None = Field(default=None)
    media_id: int | None = Field(default=None, description="MediaFile ID. 通常仅用于内部提交任务，手动提交无需指定")
    content_type: ContentType | None = Field(
        default=None, description="内容类型; 未给出时: 仅 media_id 按文件路径推断, 有 number 时按番号推断"
    )
    use_cache: set[CacheKind] = Field(
        default_factory=lambda: {CacheKind.metadata, CacheKind.trans},
        description="启用的缓存种类 (metadata: 复用 DB per-site 快照; trans: 复用译文). 空集 = 全部强制刷新",
    )
    legacy_nfo: bool = Field(default=False, description="同时读取视频旁的旧 NFO 与网上结果比对; 需要 media_id")
    no_organize: bool = Field(
        default=False, description="只刮削, 不链自动整理 (整理只由用户本人发起); 默认保持上游行为"
    )  # (fork)
    variant: str = Field(default="", description="同号有多个条目时指明刮哪一个 (没有文件的按条目重刮用)")  # (fork)
    parts: set[ScrapePart] = Field(
        default_factory=set,
        description="(fork) 只重做这几块: metadata (文本字段按库里快照重新合并) / images (海报、封面、剧照、预告片重新挑选并下载; "
        "没有封面候选时只请求没有快照的图片站) / translation (标题、简介、标签重新翻译; 复用译文缓存由 use_cache 的 trans 决定). "
        "非空时不请求任何来源站 (only_sites 点名的除外), 范围外的字段保持现值, 且默认不排自动整理; 空 = 整部",
    )
    only_sites: list[str] = Field(
        default_factory=list,
        description="(fork) 只补抓这些站: 只有它们发请求 (绕过失败冷却), 其余站只用库里的快照, 没有快照的站不请求; 空 = 照常刮所有站. 可与 parts 同用",
    )
    fresh_sites: list[str] = Field(
        default_factory=list,
        description="(fork) 这些站不复用库里的快照 (含记着的详情页地址), 强制重新请求; 其余站照常用缓存 (除非同时给了 only_sites)",
    )

    @field_validator("only_sites", "fresh_sites", mode="after")
    @classmethod
    def _clean_sites(cls, value: list[str]) -> list[str]:
        return clean_site_names(value)

    @field_validator("number", mode="before")
    @classmethod
    def _normalize_number(cls, value: object) -> object:
        if isinstance(value, str):
            stripped = value.strip()
            return stripped or None
        return value

    @model_validator(mode="after")
    def _check_source(self) -> Self:
        if self.number is None and self.media_id is None:
            raise ValueError("「番号」和「媒体文件 ID」至少填一个")
        if self.legacy_nfo and self.media_id is None:
            raise ValueError("要读旧 NFO, 需要填「媒体文件 ID」")
        if self.parts and "no_organize" not in self.model_fields_set:
            self.no_organize = True  # (fork) 按部分重刮是修补, 不顺带排整理 (整理只由用户本人发起)
        return self

    async def resolve(self, repo: Repository) -> ScrapePayload:
        """media 不存在时抛 HTTPException(404)."""
        media = await repo.get_media_file(self.media_id) if self.media_id is not None else None
        payload = self.build_payload(media)
        if payload is None:
            raise HTTPException(status_code=404, detail=f"媒体文件 {self.media_id} 不存在")
        return payload

    def build_payload(self, media: MediaFile | None) -> ScrapePayload | None:
        """``media_id`` 非空时用调用方查到的行组装; 该行为 None 时返回 None, 由调用方决定计入 missing 还是 404."""
        if self.media_id is not None:
            if media is None:
                return None
            if self.number is not None:
                return ScrapePayload(
                    number=self.number,
                    content_type=self.content_type or infer_content_type(self.number),
                    media_file_id=self.media_id,
                    use_cache=self.use_cache,
                    legacy_nfo=self.legacy_nfo,
                    no_organize=self.no_organize,  # (fork)
                    variant=self.variant,  # (fork)
                    parts=set(self.parts),  # (fork)
                    only_sites=list(self.only_sites),
                    fresh_sites=list(self.fresh_sites),
                    recheck_misses=True,  # (fork) 用户手动提交: 不沿用「查无」记忆
                    refetch_images=ScrapePart.images in self.parts,  # (fork)
                )
            parsed = parse_file_info(media.path)
            # (fork) 库里这个文件的番号优先 (用户可经 PATCH /media 改过), 没有才用文件名解析出的.
            number = (media.number or "").strip() or (parsed.number or "").strip()
            if not number:
                raise HTTPException(status_code=422, detail=f"媒体文件 {self.media_id} 认不出番号, 请填番号后再刮削")
            renumbered = number.casefold() != (parsed.number or "").casefold()
            return ScrapePayload(
                number=number,
                content_type=self.content_type or (infer_content_type(number) if renumbered else parsed.content_type),
                media_file_id=self.media_id,
                use_cache=self.use_cache,
                legacy_nfo=self.legacy_nfo,
                no_organize=self.no_organize,  # (fork)
                variant=self.variant,  # (fork)
                parts=set(self.parts),
                only_sites=list(self.only_sites),
                fresh_sites=list(self.fresh_sites),
                recheck_misses=True,  # (fork)
                refetch_images=ScrapePart.images in self.parts,  # (fork)
            )
        assert self.number is not None
        return ScrapePayload(
            number=self.number,
            content_type=self.content_type or infer_content_type(self.number),
            use_cache=self.use_cache,
            no_organize=self.no_organize,  # (fork)
            variant=self.variant,  # (fork)
            parts=set(self.parts),
            only_sites=list(self.only_sites),
            fresh_sites=list(self.fresh_sites),
            recheck_misses=True,  # (fork)
            refetch_images=ScrapePart.images in self.parts,  # (fork)
        )


class StrictSubmission(BaseModel):
    """提交模型的基类: 未知字段一律 422. 多余的键 (如错包一层 ``payload``) 不能悄悄落成默认值去执行."""

    model_config = ConfigDict(extra="forbid")


class ConfirmAllSubmission(StrictSubmission):
    """范围为空等于全库、又会真改库的任务: 真跑须显式带 ``confirm_all``; 预演 (``dry_run``) 不需要.

    ``confirm_all`` 只在提交入口校验, 不进任务载荷.
    """

    confirm_all: bool = Field(
        default=False,
        description="范围为空 (等于全库) 的真跑必须为真; 有 dry_run 的任务预演时不需要, 没有 dry_run 的任务一律需要",
    )

    def _whole_library(self) -> bool:
        """范围是否等于全库; 无范围参数的任务恒为真, 有的覆盖."""
        return True

    @model_validator(mode="after")
    def _require_confirm(self) -> Self:
        if self.confirm_all or getattr(self, "dry_run", False) or not self._whole_library():
            return self
        hint = "请开启「确认全库真跑」(confirm_all)" + (" 或先预演 (dry_run)" if hasattr(self, "dry_run") else "")
        raise ValueError(f"范围为空会改全库, {hint}")


class RefreshSubmission(StrictSubmission, RefreshPayload):
    type: Literal["refresh"]


class OrganizeSubmission(StrictSubmission, OrganizePayload):
    type: Literal["organize"]


class ScanInvalidSubmission(StrictSubmission, ScanInvalidPayload):
    type: Literal["scan_invalid"]


class DeleteSubmission(StrictSubmission, DeletePayload):
    type: Literal["delete"]


class LegacyCleanupSubmission(StrictSubmission, LegacyCleanupPayload):
    type: Literal["legacy_cleanup"]


class ScrapeSubmission(StrictSubmission, ScrapeRequest):
    type: Literal["scrape"]


class CleanupSubmission(StrictSubmission, CleanupPayload):
    type: Literal["cleanup"]


class UpscaleSubmission(StrictSubmission, UpscalePayload):
    type: Literal["upscale"]


class R18ImportSubmission(StrictSubmission, R18ImportPayload):
    type: Literal["r18_import"]


class R18ImportRoutineSubmission(StrictSubmission):  # (fork)
    """定时任务里的 r18 导入: 只有 ``force``. 「现在导入」与「查不到也换库」是人看过之后的决定, 只能手动提交."""

    type: Literal["r18_import"]
    force: bool = False


class R18RollbackSubmission(StrictSubmission, R18RollbackPayload):  # (fork)
    type: Literal["r18_rollback"]


class RescrapeSubmission(StrictSubmission, RescrapePayload):
    type: Literal["rescrape"]


class SeriesRefreshSubmission(StrictSubmission, SeriesRefreshPayload):
    type: Literal["series_refresh"]


class PosterUpscaleSubmission(StrictSubmission, PosterUpscalePayload):
    type: Literal["poster_upscale"]


class ActorRefreshSubmission(StrictSubmission, ActorRefreshPayload):  # (fork) 只用于例行任务
    type: Literal["actor_refresh"]


_SYNC_NFO_FIELD = "合并 / 改名后同步媒体库里受影响影片的 NFO (还要看设置里的「合并、改名、删除分类后同步改写 NFO」); 关掉只改库, 相关 NFO 标成「需要重写」"


class FacetDedupSubmission(StrictSubmission, FacetDedupPayload):
    type: Literal["facet_dedup"]
    sync_nfo: bool = Field(default=True, description=_SYNC_NFO_FIELD)  # (fork) 用户发起的默认照旧同步


class FacetNamesSyncSubmission(ConfirmAllSubmission, FacetNamesSyncPayload):
    type: Literal["facet_names_sync"]

    def _whole_library(self) -> bool:
        """撤回 (带 ``revert_task_id``) 只改回那次同步动过的片, 范围由任务号限定, 不算全库."""
        return self.revert_task_id is None


class ActorDupMergeSubmission(ConfirmAllSubmission, ActorDupMergePayload):
    type: Literal["actor_dup_merge"]
    sync_nfo: bool = Field(default=True, description=_SYNC_NFO_FIELD)  # (fork) 同上


class VideoInfoBackfillSubmission(StrictSubmission, VideoInfoBackfillPayload):
    type: Literal["video_info_backfill"]


class TagTranslationRepairSubmission(ConfirmAllSubmission, TagTranslationRepairPayload):
    type: Literal["tag_translation_repair"]


class NfoTagRepairSubmission(ConfirmAllSubmission, NfoTagRepairPayload):
    type: Literal["nfo_tag_repair"]


class GenreCanonicalizeSubmission(ConfirmAllSubmission, GenreCanonicalizePayload):
    type: Literal["genre_canonicalize"]
    sync_nfo: bool = Field(default=True, description=_SYNC_NFO_FIELD)  # (fork) 用户发起的默认照旧同步

    def _whole_library(self) -> bool:
        return self.tags is None


class TagTranslateLeftoverSubmission(ConfirmAllSubmission, TagTranslateLeftoverPayload):
    type: Literal["tag_translate_leftover"]


class SemanticIndexSubmission(StrictSubmission):
    type: Literal["semantic_index"]
    limit: int | None = Field(default=None, ge=1, description="单次最多处理的条目数; 空表示全库")
    force: bool = Field(default=False, description="忽略未变化的跳过判据, 全部重算")
    kinds: list[EmbeddingKind] = Field(
        default_factory=lambda: list(EmbeddingKind),
        min_length=1,
    )


class SemanticBenchmarkSubmission(StrictSubmission):
    type: Literal["semantic_benchmark"]


class ActorScrapeSubmission(StrictSubmission):
    type: Literal["actor_scrape"]
    actor_id: int = Field(description="Actor 实体 ID")
    use_cache: set[CacheKind] = Field(
        default_factory=lambda: {CacheKind.metadata, CacheKind.trans},
        description="启用的缓存种类 (metadata: 复用 Actor.raw; trans: 预留译文). 空集 = 全部强制刷新",
    )
    ask_javdb: bool = Field(
        default=False,
        description="(fork) 用户在单个演员页手动重刮: javdb 按需模式下也请求 javdb; 批量提交不设 (默认不问)",
    )


class ActorOverviewTranslateSubmission(StrictSubmission, ActorOverviewTranslatePayload):
    type: Literal["actor_overview_translate"]


class ActorPushSubmission(ConfirmAllSubmission, ActorPushPayload):
    type: Literal["actor_push"]

    def _whole_library(self) -> bool:
        """只有「全部演员 + 覆盖」会改全库; 不覆盖时只补空字段、更新 amane 自己写过的文本."""
        return not self.actor_ids and self.force


TaskSubmission = Annotated[
    RefreshSubmission
    | OrganizeSubmission
    | ScanInvalidSubmission
    | DeleteSubmission
    | LegacyCleanupSubmission
    | ScrapeSubmission
    | CleanupSubmission
    | UpscaleSubmission
    | R18ImportSubmission
    | R18RollbackSubmission  # (fork)
    | ActorScrapeSubmission
    | ActorPushSubmission
    | ActorOverviewTranslateSubmission
    | RescrapeSubmission
    | SemanticIndexSubmission
    | SemanticBenchmarkSubmission
    | SeriesRefreshSubmission
    | PosterUpscaleSubmission
    | FacetDedupSubmission
    | FacetNamesSyncSubmission
    | ActorDupMergeSubmission
    | NfoTagRepairSubmission
    | GenreCanonicalizeSubmission
    | VideoInfoBackfillSubmission
    | TagTranslationRepairSubmission
    | TagTranslateLeftoverSubmission,
    Field(discriminator="type"),
]


RoutineSubmission = Annotated[
    CleanupSubmission
    | UpscaleSubmission
    | R18ImportRoutineSubmission  # (fork)
    | RescrapeSubmission
    | SemanticIndexSubmission
    | SeriesRefreshSubmission
    | PosterUpscaleSubmission
    | ActorRefreshSubmission,  # (fork)
    Field(discriminator="type"),
]


class TaskBatchSubmitRequest(BaseModel):
    """逐项与 ``POST /tasks`` 的 body 同形, 只是包成数组."""

    model_config = ConfigDict(extra="forbid")

    submissions: list[TaskSubmission] = Field(min_length=1, max_length=1000)
    """上限是单次请求的任务条数, 与既有批量端点的 id 列表同口径."""


class RetranslateRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    library_id: int | None = Field(default=None, description="只处理该库; 缺省为全部库")
    metadata_ids: list[int] | None = Field(  # (fork)
        default=None,
        max_length=5000,
        description="只处理这些影片 (片库里选中的, 或当前筛选范围的影片); 与 library_id 同时给时取交集. 给了它就不算「全库」, 真跑不必 confirm_all",
    )
    dry_run: bool = Field(default=False, description="只统计并列出番号, 不建任务")
    confirm_all: bool = Field(default=False, description="不指定库也不指定影片 (全部库) 的真跑必须为真; 预演不需要")

    @model_validator(mode="after")
    def _require_confirm(self) -> Self:
        if self.library_id is None and self.metadata_ids is None and not self.dry_run and not self.confirm_all:
            raise ValueError("范围为空会改全库, 请开启「确认全库真跑」(confirm_all) 或先预演 (dry_run)")
        return self


class RetranslateResponse(BaseModel):
    """简介仍含日文假名 (译文失败留原文) 的影片, 以及补救刮削的提交结果."""

    matched: int
    """简介没翻成、有关联文件的文件数."""
    numbers: list[str]
    """涉及的番号 (去重, 按文件顺序)."""
    submitted: int = 0
    """实际入队的刮削任务数; dry_run 时为 0."""
    overwritten: int = 0
    """其中覆盖了既有排队刮削任务载荷的条数."""
    task_ids: list[int] = Field(default_factory=list)


class TaskBatchSubmitResponse(BaseModel):
    submitted: int
    """实际入队的条数; ACTOR_SCRAPE 复用既有 queued/running 任务、刮削覆盖既有排队任务时也计入."""
    overwritten: int = 0
    """``submitted`` 里属于「同一文件已有排队中的刮削任务, 载荷被新提交覆盖」的条数."""
    missing: int
    """目标实体不存在的条数 (404). 三个计数之和等于请求的条数."""
    skipped: int
    """与同请求内前面某条语义重复 (同番号同文件 / 同演员) 而丢弃的条数."""
    task_ids: list[int]
    """与请求同序, 已去掉被丢弃的条目."""
