from datetime import datetime
from enum import StrEnum
from typing import TYPE_CHECKING, Literal, Self

from pydantic import BaseModel, ConfigDict, Field, field_serializer, field_validator, model_validator

from ...db import Metadata
from ...db.completeness import ActorsUnknown, CompletenessState
from ...db.discard import DiscardRecord
from ...db.embeddings import EmbeddingKind
from ...db.repo_types import USER_RATING_MAX
from ...enums import ActorGender, CompletenessItem, MetadataField
from ...handlers import CacheKind, ScrapePart
from ...handlers.scrape_parts import clean_site_names  # (fork)
from ...library.discard import ArchiveState, UnreachableCause
from ...parsing import ContentType, Mosaic
from ...utils.model import anyof_extras, create_partial_model, kv
from .comments import CommentResponse
from .compilations import CompilationBadge  # (fork)
from .costars import CostarItem
from .crop import CropBoxRequest
from .media import MediaFileResponse
from .performer_flag import PerformerFlagInfo  # (fork)
from .user_tags import UserTagLinksResponse, UserTagResponse

_METADATA_FIELD_VALUES = frozenset(str(field) for field in MetadataField)


class FilePhaseSummary(BaseModel):
    """条目相位聚合; 判定见 ``parsing/file_info.py::summarize_file_phases``, definition 取最高档."""

    has_subtitle: bool = False
    censored: bool = False
    uncensored: bool = False
    mosaics: list[Mosaic] = []
    definition: str | None = None


class MetadataListItem(BaseModel):
    """列表与语义检索的条目: 不含 raw / field_sources, 详情才返回全量."""

    id: int
    number: str
    variant: str = ""
    """同号不同片的区分值 (年份或序号), 主条目为空; 只读, 只用于详情页在番号旁区分显示."""
    content_type: ContentType
    title: str | None = None
    actors: list[str] = []
    studio: str | None = None
    publisher: str | None = None
    release: str | None = None
    release_physical: str | None = None
    release_digital: str | None = None
    runtime: int | None = None
    tags: list[str] = []
    series: str | None = None
    plot: str | None = None
    directors: list[str] = []
    poster_url: str | None = None
    thumb_url: str | None = None
    trailer_url: str | None = None
    extrafanart: list[str] = []
    score: float | None = None
    """生效分: 个人评分优先, 其次综合评分."""
    user_rating: float | None = None
    rating: float | None = None
    """综合评分 (只读)."""
    vr: bool = False
    poster_urls: list[str] = []
    thumb_urls: list[str] = []
    trailer_urls: list[str] = []
    extrafanart_urls: dict = {}
    scores: dict[str, float] = {}
    external_ids: dict = {}
    source_urls: dict = {}
    locked_fields: list[MetadataField] = []

    @field_validator("locked_fields", mode="before")
    @classmethod
    def _drop_unknown_locks(cls, value: object) -> object:
        """非法存量锁值忽略."""
        if not isinstance(value, list):
            return []
        return list(dict.fromkeys(item for item in value if isinstance(item, str) and item in _METADATA_FIELD_VALUES))

    file_count: int = 0
    file_phase: FilePhaseSummary = Field(default_factory=FilePhaseSummary)
    is_favorite: bool | None = None
    """收藏态由功能标签表达, 不是条目列; 列表按页一次查完, 详情单独查.

    三态: 只有列表与详情查询会填它, 单条写接口原样回条目而不查标签, 因此留空表示「本次响应不为
    收藏态背书」, 与「明确未收藏」的 false 区分开. 客户端写后一律重取列表, 不按响应回填.
    """
    is_wanted: bool | None = None  # (fork)
    """想要 (下载列表里进行中); 三态同 ``is_favorite``."""
    is_owned: bool | None = None  # (fork)
    """拥有 (有在库视频, 或 115 上有视频 / 压缩包); 三态同 ``is_favorite``."""
    discarded_at: datetime | None = None
    """弃置时刻; 非空即弃置状态 (视频已移出媒体库, 只留元数据与预告片)."""
    missing: list[CompletenessItem] = []
    """缺失的必需信息项 (必需项见设置 ``completeness.required``); 只有列表与详情查询会填, 单条写接口留空."""
    missing_source_none: list[CompletenessItem] = []
    """``missing`` 中所有来源快照都没给这一项的子集 (来源本来就没有, 重新刮削也补不上)."""
    actors_unknown: ActorsUnknown | None = None  # (fork)
    """演员名单为空时的原因 (网上没有名单 / 只有男演员); 有名单为空. 只列表与详情查询会填; 列表用「缺指定项: 演员」筛出这些片."""
    performer_flag: PerformerFlagInfo | None = None  # (fork)
    """可能含变性/伪娘类演员 (变性人 / 伪娘 / 女装男性) 的提示与依据; 没有标记或不提示为空. 只列表与详情查询会填."""
    compilation: CompilationBadge | None = None  # (fork)
    """这部片是合集时的种类与收录情况; 不是合集为空. 只列表与详情查询会填."""
    created_at: datetime | None = None
    updated_at: datetime | None = None


class MetadataResponse(MetadataListItem):
    """详情与单条写接口的全量条目: 在列表项之上补 raw / field_sources / 弃置记录."""

    field_sources: dict = {}
    raw: dict = {}
    discard: DiscardRecord | None = None
    """弃置的原因、评价与压缩包位置; 只在弃置状态下有值."""

    @field_serializer("discard")
    def _hide_password_fingerprints(self, record: DiscardRecord | None):
        """(fork) 密码指纹只留在库里和弃置包里, 接口只给钥匙编号."""
        if record is None:
            return None
        hidden = {"password_id", "data_password_id", "internal_password_id"}
        return record.model_dump(mode="json", exclude={"archives": {"__all__": hidden}})


if TYPE_CHECKING:
    type PartialMetadata = Metadata

# 外部可写字段: 排除只读列 (id/number/content_type/时间戳/实体日与配信日/派生的综合评分 rating), 仅后端可写字段 (raw/field_sources 由刮削写入) 与锁列 (经 PUT locks 管理).
PartialMetadata = create_partial_model(
    Metadata,
    ignore_fields=(
        "id",
        "number",
        "variant",
        "content_type",
        "created_at",
        "updated_at",
        "raw",
        "field_sources",
        "lineage_judgment_id",
        "locked_fields",
        "user_locked_fields",
        "rating",
        "release_physical",
        "release_digital",
        "discarded_at",
        "discard",
    ),
    json_schema_extras={
        "extrafanart_urls": anyof_extras(kv({"v-x-long": True})),
        "user_rating": anyof_extras({"minimum": 0, "maximum": USER_RATING_MAX}),
        "release": anyof_extras(
            {
                "description": "发行日 (YYYY-MM-DD); 也可输入带时刻的 ISO 串, 服务端只保留日期",
                "examples": ["2020-01-01"],
            }
        ),
    },
)


class SemanticHitInfo(BaseModel):
    """语义检索的命中图片: 与列表项按 id 对应, 不扩展列表项模型本身."""

    id: int
    kind: EmbeddingKind
    resource_url: str
    """命中图片的资源定位串; 剧照由前端经资源代理渲染."""
    similarity: float
    """同一次查询内的排序分; 跨查询不可比."""


class MetadataListResponse(BaseModel):
    items: list[MetadataListItem]
    total: int
    semantic_hits: list[SemanticHitInfo] = Field(default_factory=list)


class CompletenessEntry(BaseModel):
    item: CompletenessItem
    state: CompletenessState
    required: bool
    """该项是否在设置 ``completeness.required`` 里."""
    reason: ActorsUnknown | None = None  # (fork)
    """只有「演员」项缺时有值: 演员不详的原因."""


class CompletenessStatsItem(BaseModel):
    item: CompletenessItem
    required: bool
    missing: int
    """缺这一项的影片数."""
    source_none: int
    """``missing`` 中来源本来就没有的部分; ``missing - source_none`` 即「没刮到」."""


class CompletenessStatsResponse(BaseModel):
    """口径: 全库, 不含已弃置的影片; 不随列表筛选、搜索变化."""

    total: int
    items: list[CompletenessStatsItem]


class MetadataDetailResponse(BaseModel):
    metadata: MetadataResponse
    internal_restore_pending: bool = False
    """(fork) 撤销弃置时缓存包没还原成, 可经 ``POST /metadata/{id}/discard/restore-internal`` 补做."""
    edition_gap_minutes: int | None = None
    """(fork) 文件与各版本片长都对不上时, 比最接近的长 (正) / 短 (负) 多少分钟."""
    trailer_local_url: str | None = None
    """预告片已下载在本地资源库时的站内地址; 播放优先用它, 断网或换了出口也能看. 本地没有 (未下载 / 已清理) 为空."""
    poster_crop_source: str | None = None
    """手动裁海报时后端会从哪张图裁 (``media.cover_orient.crop_source``): 当前海报的裁切来源 → 第一张竖图 → 第一张封面.
    裁切对话框显示这张图, 框选的坐标才和后端裁的是同一张 (fanart 主选提前成横图后, 它不一定是 ``thumb_urls[0]``)."""
    completeness: list[CompletenessEntry] = []
    """全部检查项的逐项状态."""
    files: list[MediaFileResponse]
    user_tags: list[UserTagResponse] = []
    comments: list[CommentResponse] = []
    actor_ids: dict[str, int] = {}
    actor_genders: dict[str, ActorGender] = {}
    director_ids: dict[str, int] = {}
    tag_ids: dict[str, int] = {}
    studio_id: int | None = None
    publisher_id: int | None = None
    series_id: int | None = None
    contained_in: int = 0
    """(fork) 收录了这部片的合集数; 名单见 ``GET /compilations/movie/{id}``."""
    contains: int = 0
    """(fork) 这部片收录名单的条数 (不含可能的, 含用户去掉的): 不记成合集的片 (附赠总集编碟) 也可能有."""


class MergeRequest(BaseModel):
    selections: dict[str, str] = Field(description="field_name -> source_key 映射")


class MetadataMergeEntriesRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")  # (fork) 写错键名回 422, 不按「没给」执行

    target_id: int = Field(description="合并目标 Metadata ID; 其字段与已有站点快照保持不变")
    source_ids: list[int] = Field(
        min_length=1, max_length=1000, description="待合并的 Metadata ID 列表; 按顺序补入 raw 快照"
    )
    rescrape: bool = Field(
        default=False,
        description="合并后按当前优先级对目标番号入队 SCRAPE, 复用 raw 缓存重新聚合字段",
    )


class MetadataLocksRequest(BaseModel):
    """整体替换锁定字段集合."""

    model_config = ConfigDict(extra="forbid")  # (fork) 写错键名回 422, 不按「没给」执行

    fields: list[MetadataField] = Field(default_factory=list, description="锁定的字段集合; 空集解除全部锁定")
    mark_user: list[MetadataField] = Field(
        default_factory=list,
        description="明确要锁住的字段 (「全部锁定」): 不论原来是否已锁都记为用户加的锁, 旧版本导入留下的锁也转成用户锁",
    )


class CropPosterRequest(CropBoxRequest):
    """从封面图按像素框裁切海报 (相对 thumb 当前本地文件像素; 含就地超分后尺寸)."""


class MetadataBatchScrapeRequest(BaseModel):
    """批量重刮; 不认识的字段 (如 ``dry_run``) 一律 422, 免得调用方以为只是预演而真提交了任务 (Q190, 同 Q170)."""

    model_config = ConfigDict(extra="forbid")

    ids: list[int] = Field(min_length=1, max_length=1000, description="Metadata ID 列表")
    content_type: ContentType | None = Field(
        default=None, description="内容类型; None = 用条目已落定的类型 (不重新推断)"
    )
    use_cache: set[CacheKind] = Field(
        default_factory=lambda: {CacheKind.metadata, CacheKind.trans},
        description="启用的缓存种类 (metadata: 复用 DB per-site 快照; trans: 复用译文). 空集 = 全部强制刷新",
    )
    reimport_reset: bool = Field(
        default=False,
        description="旧 NFO 导入成功后清上一轮字段审核, 并解开没有用户证据的锁 (见 ScrapePayload.reimport_reset). "
        "按条目重刮没有文件, 开启时各条目改带已绑定的文件 (同按条目重刮的选法) 去读它旁边的旧 NFO, 强制读旧 NFO 且不排自动整理; 没绑文件的条目照常按番号刮, 此项不起作用",
    )
    no_organize: bool = Field(default=False, description="这批重刮不排自动整理")
    parts: set[ScrapePart] = Field(
        default_factory=set,
        description="(fork) 只重做这几块 (metadata / images / translation), 见 ScrapeRequest.parts; 空 = 整部. 非空时默认不排自动整理",
    )
    only_sites: list[str] = Field(default_factory=list, description="(fork) 只补抓这些站, 见 ScrapeRequest.only_sites")
    fresh_sites: list[str] = Field(
        default_factory=list, description="(fork) 这些站强制重新请求, 见 ScrapeRequest.fresh_sites"
    )
    reimport_fields: list[MetadataField] = Field(
        default_factory=list,
        description="只在 reimport_reset 开启时生效: 限定清行与解锁的字段, 范围外的锁与审核行不动; 空 = 全部字段",
    )

    @field_validator("only_sites", "fresh_sites", mode="after")
    @classmethod
    def _clean_sites(cls, value: list[str]) -> list[str]:  # (fork)
        return clean_site_names(value)

    @model_validator(mode="after")
    def _fields_need_reset(self) -> Self:
        if self.reimport_fields and not self.reimport_reset:
            raise ValueError("reimport_fields 只在 reimport_reset 开启时生效")
        if self.reimport_reset and self.parts and ScrapePart.metadata not in self.parts:
            raise ValueError("reimport_reset 要重判文本字段, parts 里必须含 metadata")  # (fork)
        if self.parts and "no_organize" not in self.model_fields_set:
            self.no_organize = True  # (fork) 按部分重刮不顺带排整理
        return self


class MetadataBatchScrapeResponse(BaseModel):
    submitted: int = Field(description="成功提交的任务数")
    missing: int = Field(description="不存在的 id 数量")
    skipped: int = Field(default=0, description="请求内重复的 id 数量; 已去重")
    task_ids: list[int] = Field(description="提交的任务 id 列表")


class MetadataBatchAction(StrEnum):
    """影片批量动作; 全部幂等. 新增动作时 ``MetadataBatchResponse`` 的字段按动作解释."""

    FAVORITE = "favorite"
    UNFAVORITE = "unfavorite"
    DELETE = "delete"


class MetadataBatchRequest(BaseModel):
    """对一批影片执行同一动作; 重复 id 去重, 计数以去重后的条目数为准.

    动作信封只有一个 ``ids``: 需要额外参数的动作 (刮削的缓存开关、用户标签的标签 id) 不走这里,
    仍留在各自的端点上.
    """

    ids: list[int] = Field(min_length=1, max_length=1000, description="Metadata ID 列表")
    action: MetadataBatchAction = Field(
        description="favorite 置为已收藏, unfavorite 置为未收藏, delete 删除条目; 三者均幂等"
    )


class MetadataBatchResponse(BaseModel):
    """批量动作的结果计数, 字段按 action 解释; 未定义的结果恒为空."""

    changed: int = 0
    """favorite / unfavorite: 收藏位发生写入的条目数."""
    unchanged: int = 0
    """favorite / unfavorite: 已处于目标态的条目数."""
    deleted: int = 0
    """delete: 实际删除的条目数."""
    missing: int = 0
    """不存在的条目 id 数."""
    skipped: int = 0
    """请求内重复的条目 id 数; 已去重."""


class MetadataUserTagsRequest(BaseModel):
    """用户标签挂载; 标签按 id 指定."""

    ids: list[int] = Field(min_length=1, max_length=1000, description="Metadata ID 列表")
    user_tag_ids: list[int] = Field(min_length=1, max_length=1000, description="用户标签 ID 列表")
    action: Literal["attach", "detach"] = Field(description="attach 为并入, detach 为移除; 两者均幂等")


class MetadataUserTagsResponse(UserTagLinksResponse):
    skipped: int = Field(default=0, description="请求内重复的条目 id 数量; 已去重")


DISCARD_MAX_REASONS = 20
DISCARD_MAX_REASON_LENGTH = 64
DISCARD_MAX_COMMENT_LENGTH = 2000


class MetadataDiscardRequest(BaseModel):
    """弃置一部影片: 原因 (预设与自填) 与文字评价. 新原因会自动加进设置里的预设."""

    model_config = ConfigDict(extra="forbid")  # 未知字段 422 (写错字段名不会被悄悄忽略)

    reasons: list[str] = Field(
        default_factory=list, max_length=DISCARD_MAX_REASONS, description="弃置原因; 去首尾空白、去空、去重"
    )
    comment: str = Field(default="", max_length=DISCARD_MAX_COMMENT_LENGTH, description="文字评价, 可空")

    @field_validator("reasons")
    @classmethod
    def _clean_reasons(cls, value: list[str]) -> list[str]:
        cleaned = list(dict.fromkeys(item.strip() for item in value if item.strip()))
        for item in cleaned:
            if len(item) > DISCARD_MAX_REASON_LENGTH:
                raise ValueError(f"单条原因最长 {DISCARD_MAX_REASON_LENGTH} 个字符")
        return cleaned

    @field_validator("comment")
    @classmethod
    def _strip_comment(cls, value: str) -> str:
        return value.strip()


class MetadataDiscardRestoreRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    clear_only: bool = Field(
        default=False,
        description="只清除弃置状态, 不解压放回; 压缩包已不在时由用户确认后使用 (不带它而压缩包缺失会被拒绝)",
    )


class MetadataDiscardTaskResponse(BaseModel):
    task_id: int


DISCARD_BATCH_MAX_ITEMS = 500


class DiscardSkipReason(StrEnum):
    """批量弃置 / 撤销里单部影片被跳过的原因; 与单部端点的拒绝条件一一对应."""

    DUPLICATE = "duplicate"
    NOT_FOUND = "not_found"
    ALREADY_DISCARDED = "already_discarded"
    NOT_DISCARDED = "not_discarded"
    NO_MEDIA = "no_media"
    TASK_ACTIVE = "task_active"
    ARCHIVE_MISSING = "archive_missing"
    ARCHIVE_PRESENT = "archive_present"
    ARCHIVE_PARTIAL = "archive_partial"
    ARCHIVE_UNREACHABLE = "archive_unreachable"
    ARCHIVE_RELOCATED = "archive_relocated"
    ARCHIVE_ON_CLOUD = "archive_on_cloud"
    """(fork) 本机没有, 115 上有: 从 115 取回再撤销 (``/cloud115/jobs/undiscard``)."""
    PLAN_CHANGED = "plan_changed"
    RECORD_CORRUPT = "record_corrupt"


class MetadataDiscardBatchItem(MetadataDiscardRequest):
    model_config = ConfigDict(extra="forbid")

    metadata_id: int


class MetadataDiscardBatchRequest(BaseModel):
    """批量弃置: 每部影片各带原因与评价, 校验与单部端点一致; 设置不全时整批拒绝 (409). 未知字段 422 (Q190)."""

    model_config = ConfigDict(extra="forbid")

    items: list[MetadataDiscardBatchItem] = Field(
        min_length=1, max_length=DISCARD_BATCH_MAX_ITEMS, description="待弃置的影片; 重复 id 只取第一条"
    )


class DiscardRestoreMode(StrEnum):
    """批量撤销弃置时压缩包缺失怎么办, 由后端逐部判断."""

    RESTORE = "restore"
    """只放回: 压缩包缺失的跳过 (archive_missing)."""
    AUTO = "auto"
    """压缩包都在的放回; 一个都不在 (或记录里没有压缩包) 的只清除弃置状态; 部分缺失的跳过 (archive_partial),
    免得清掉状态后留下没有记录指向的压缩包; 无法访问 / 在旧位置 / 记录已损坏的跳过, 不替用户决定清除."""
    CLEAR_ONLY = "clear_only"
    """只清除弃置状态: 压缩包仍在原位置的跳过 (archive_present), 因为清掉后压缩包就没有记录指向了."""


class MetadataDiscardRestoreBatchRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")  # 未知字段 422 (Q190)

    ids: list[int] = Field(min_length=1, max_length=DISCARD_BATCH_MAX_ITEMS, description="Metadata ID 列表")
    mode: DiscardRestoreMode = Field(default=DiscardRestoreMode.RESTORE, description="压缩包缺失时的处理, 见枚举说明")
    dry_run: bool = Field(default=False, description="只判断不入队: 返回会放回 / 只清状态的影片与跳过清单")
    expected_clear_only_ids: list[int] | None = Field(
        default=None,
        max_length=DISCARD_BATCH_MAX_ITEMS * 20,
        description="试算 (dry_run) 得到的「只清状态」影片 id. 真提交时带上: 后端现算的结果和它不一致的影片 "
        "(压缩包回来了、盘掉线了) 跳过并记 plan_changed, 不会按过期的计划清状态",
    )


class DiscardedDataDeleteRequest(BaseModel):
    """删除全部弃置片的数据: ``confirm`` 须等于此刻弃置片的数量 (字符串), 对不上就拒绝, 什么也不删."""

    model_config = ConfigDict(extra="forbid")

    confirm: str = Field(description="弃置片数量 (十进制字符串); 与服务端此刻数出的数量不符时 409")
    ids_digest: str = Field(
        description="``GET /metadata/discarded-data/summary`` 给的弃置片 id 摘要; 换了一批 (数量没变) 时 409"
    )


class DiscardedDataSummaryResponse(BaseModel):
    count: int
    ids_digest: str


class DiscardedDataDeleteResponse(BaseModel):
    """删除弃置片的数据的结果. 只涉及项目数据 (数据库、数据目录), NAS / 115 上的文件不在其中."""

    deleted: int = Field(description="删掉的影片数")
    numbers: list[str] = Field(default_factory=list, description="删掉的番号 (有版本区分的带 |版本)")
    resources_removed: int = 0
    bytes_freed: int = 0
    resource_failures: int = 0
    lineage_rows: int = Field(default=0, description="第二层里一并删掉的记录行数")
    lineage_error: str | None = Field(default=None, description="第二层清理失败的原因 (主库已删, 启动时补清)")
    sources_rows: int = Field(default=0, description="第一层里删掉 (并备份) 的行数")
    sources_error: str | None = Field(default=None, description="第一层清理没做完的原因 (启动时补清)")


class DiscardBatchSkipped(BaseModel):
    metadata_id: int
    reason: DiscardSkipReason
    detail: str = Field(default="", description="人读的说明 (与单部端点的错误文字一致)")


class MetadataDiscardBatchResponse(BaseModel):
    submitted: int = Field(description="成功入队的任务数")
    skipped: list[DiscardBatchSkipped] = Field(description="被跳过的影片及原因")
    task_ids: list[int] = Field(description="入队的任务 id 列表")
    group_id: int | None = Field(default=None, description="这一批任务所在的任务组; 没有入队时为空")


class MetadataDiscardRestoreBatchResponse(MetadataDiscardBatchResponse):
    restore_count: int = Field(default=0, description="放回 (解压) 的影片数; dry_run 时是将要放回的数")
    clear_only_count: int = Field(default=0, description="只清除弃置状态的影片数; dry_run 时是将要清除的数")
    restore_ids: list[int] = Field(default_factory=list, description="放回的影片 id (dry_run 时是将要放回的)")
    clear_only_ids: list[int] = Field(default_factory=list, description="只清状态的影片 id (dry_run 时是将要清除的)")


class DiscardInternalRestoreResponse(BaseModel):
    files: int
    rows: int
    conflicts: int


class DiscardPackStatus(BaseModel):
    """(fork) 一个包 (视频 rar / ``.data`` / ``.internal``) 在哪、是否加密、用哪把钥匙 (只给编号)."""

    path: str = Field(description="写包时登记的位置")
    found_path: str | None = Field(
        default=None, description="不在登记位置、但在等待上传文件夹里按文件名找到时的位置 (从 115 取回的)"
    )
    state: ArchiveState = Field(description="同视频包的 state: present / missing / unreachable / relocated")
    encrypted: bool
    key_id: str | None = None
    remote_path: str | None = Field(default=None, description="传到 115 以后的位置; 没传过为空")


class DiscardArchiveStatus(BaseModel):
    video_pack: DiscardPackStatus | None = None
    data_pack: DiscardPackStatus | None = None
    internal_pack: DiscardPackStatus | None = None
    archive_path: str
    video_path: str
    exists: bool
    state: ArchiveState = Field(
        description="present 在原位置, 或在等待上传文件夹里按文件名找到; missing 盘符和等待上传文件夹都能访问但文件不在; unreachable 无法访问, 判不了 "
        "(原因见 cause); relocated 路径不在当前等待上传文件夹下面 (设置改过), 判不了"
    )
    cause: UnreachableCause | None = Field(
        default=None,
        description="state 为 unreachable 时: root_unset 没设置等待上传文件夹; root_missing 它不存在; disk_offline 盘符或共享未连接",
    )


class MetadataDiscardArchivesResponse(BaseModel):
    """弃置记录里每个压缩包现在是否还在原位置, 撤销前用来决定能否解压放回."""

    archives: list[DiscardArchiveStatus]


class MetadataCostarsResponse(BaseModel):
    items: list[CostarItem]


class MetadataCostarRevokeRequest(BaseModel):
    name: str = Field(min_length=1, description="要撤回的共演名 (记录里的名字)")


class ImageImportResponse(BaseModel):
    """手动导入图片的结果 (本 fork). ``poster_recropped``: 导入封面时海报是否已从它重裁 (``None`` 表示不适用)."""

    metadata: MetadataResponse
    poster_recropped: bool | None = None
    note: str | None = None
