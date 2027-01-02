from datetime import datetime
from enum import StrEnum
from typing import TYPE_CHECKING, Annotated, Any, Literal, cast

from pydantic import BaseModel, ConfigDict, Field, computed_field, field_validator

from ...db.models import Actor, ActorOverviewFilter, OverviewTranslationStatus
from ...enums import ActorField, ActorGender, Language
from ...handlers.models import CacheKind
from ...utils.dates import date_precision
from ...utils.model import create_partial_model
from .crop import CropBoxRequest
from .performer_flag import PerformerFlagInfo  # (fork)
from .user_tags import UserTagResponse

_ACTOR_FIELD_VALUES = frozenset(str(field) for field in ActorField)


def normalize_actor_locks(value: object) -> list[ActorField]:
    """过滤非法存量锁值并去重 (保序)."""
    if not isinstance(value, list):
        return []
    out: list[ActorField] = []
    for item in value:
        if not isinstance(item, str) or item not in _ACTOR_FIELD_VALUES:
            continue
        field = ActorField(item)
        if field not in out:
            out.append(field)
    return out


# (fork)
class ActorOverviewSourceResponse(BaseModel):
    """简介原文 (第一层数据) 及其来源; 来源只在快照里的简介与当前简介一致时才填, 手写 / 合并带来的没有来源站."""

    text: str
    kind: Literal["site", "manual", "unknown"] = Field(
        description="site 站点抓取; manual 用户手写并加锁; unknown 来源对不上"
    )
    site: str | None = None
    url: str | None = None
    lang: Literal["ja", "en", "zh"] | None = Field(default=None, description="来源语言; 判不出为空")
    fetched_at: datetime | None = Field(default=None, description="抓取时间; 没有记录时为空 (界面不显示)")


class ActorOverviewTranslationResponse(BaseModel):
    """对应当前原文的译文记录 (第二层数据): 译文本身是 ``overview`` 显示值, 这里是复现信息."""

    status: OverviewTranslationStatus
    source_lang: str | None = None
    target_lang: Language | None = None
    model: str | None = Field(default=None, description="翻译用的模型; 简繁转换为空")
    prompt_digest: str | None = Field(default=None, description="翻译提示词摘要; 提示词变了摘要就变")
    translated_at: datetime | None = Field(
        default=None,
        description="最近一次翻译尝试的时间 (成功或失败, UTC); 强制重译被校验挡下时不变, 仍是现有译文的生成时间",
    )
    error_kind: str | None = Field(
        default=None,
        description="失败原因. status 为 failed 时是这次翻译失败的原因; status 为 ok 时有值表示最近一次强制重译未通过"
        " (如 names_altered), 仍显示旧译文",
    )
    error_status_code: int | None = None
    error_retry: str | None = Field(
        default=None, description="失败前重问所用的策略 (不合格的失败记走到过的最新问法); 没重问过为空"
    )
    attempts: int = 0


class ActorResponse(BaseModel):
    """详情填全量; 列表 (`GET /actors`) 只填卡片/表格字段, 其余 (简介/别名/标签/源字典/raw/锁) 为空."""

    id: int
    name: str
    count: int = 0
    aliases: list[str] = Field(default_factory=list, description="别名行 (保序; 不含展示名)")
    user_tags: list[UserTagResponse] = Field(default_factory=list, description="用户标签 (仅详情)")
    gender: ActorGender = ActorGender.UNKNOWN
    birthday: str | None = None
    birthplace: str | None = None
    height: int | None = None
    bust: int | None = None
    waist: int | None = None
    hip: int | None = None
    cup: str | None = None
    # (fork)
    overview: str | None = Field(default=None, description="简介显示值: 翻译成功时是译文, 否则是原文")
    overview_translation_status: ActorOverviewFilter | None = Field(
        default=None,
        description="简介翻译状态 (列表与详情同口径: 记录是否仍对应当前原文): ok / failed / skipped, pending 为有简介但还没有对应记录; "
        "没有简介或简介被锁定且无记录为空",
    )
    overview_source: ActorOverviewSourceResponse | None = Field(
        default=None, description="简介原文及来源 (第一层), 仅详情; 译文生效时 overview 与它不同"
    )
    overview_translation: ActorOverviewTranslationResponse | None = Field(
        default=None, description="简介译文记录 (第二层), 仅详情"
    )
    tagline: str | None = None
    """(fork) 显示值: 有译文时是译文."""
    tagline_original: str | None = None
    """(fork) 来源给的原文."""
    image_urls: list[str] = Field(default_factory=list)
    provider_ids: dict[str, str] = Field(default_factory=dict)
    source_urls: dict[str, str] = Field(default_factory=dict)
    field_sources: dict[str, str] = Field(default_factory=dict)
    raw: dict[str, dict[str, Any]] = Field(default_factory=dict)
    locked_fields: list[ActorField] = []
    is_favorite: bool | None = None
    """收藏态由功能标签表达, 不是演员列; 列表按页一次查完, 详情单独查.

    三态: 只有列表与详情查询会填它, 单条写接口原样回演员而不查标签, 因此留空表示「本次响应不为
    收藏态背书」, 与「明确未收藏」的 false 区分开. 客户端写后一律重取列表, 不按响应回填.
    """
    performer_flag: PerformerFlagInfo | None = None  # (fork)
    """是 / 可能是变性/伪娘类演员的提示与依据; 没有标记或不提示为空. 只列表与详情查询会填."""
    data_exhausted_at: datetime | None = None
    """各站已查、来源没有资料的判定时间 (``Actor.data_exhausted_at``); 没有判定为空."""
    updated_at: datetime | None = None

    @field_validator("locked_fields", mode="before")
    @classmethod
    def _drop_unknown_locks(cls, value: object) -> object:
        """非法存量锁值忽略."""
        return normalize_actor_locks(value)

    # (fork)
    @computed_field(
        description="生日的精度: day 完整日期 / month 只有年月 / year 只有年份 (不显示假日期); 没有生日为空"
    )  # type: ignore[prop-decorator]
    @property
    def birthday_precision(self) -> Literal["day", "month", "year"] | None:
        precision = date_precision(self.birthday)
        return cast("Literal['day', 'month', 'year'] | None", precision)


class ActorListResponse(BaseModel):
    items: list[ActorResponse]
    total: int


class ActorIdentityRecordResponse(BaseModel):
    """一个站点结果的身份核对判定与依据 (只读)."""

    site: str
    source_url: str | None = None
    """(fork) 该站快照里的页面网址, 没采用的站也给, 供人打开核对; 快照没有网址时为空."""
    evidence: str
    status: str
    common_films: int
    listed_films: int
    reason: str
    detail: dict[str, Any]
    snapshot_fetched_at: str | None = None
    assessed_at: datetime


class ActorFieldReviewResponse(BaseModel):
    """多来源取值无法定论 / 站点结果疑似错人的待审行 (只读; 审核操作后续再做)."""

    id: int
    resolution: str | None = None
    """(fork) 结案方式; ``auto_`` 开头是程序按规则结的, 可撤销、可改为「是她」."""
    field: str
    kind: str
    status: str
    candidates: dict[str, list[str]]
    kept_value: str | int | None = None
    reason: str
    updated_at: datetime


class ActorIdentityResponse(BaseModel):
    records: list[ActorIdentityRecordResponse]
    reviews: list[ActorFieldReviewResponse]


class ActorScrapeRequest(BaseModel):
    use_cache: set[CacheKind] = Field(
        default_factory=lambda: {CacheKind.metadata, CacheKind.trans},
        description="启用的缓存种类 (metadata: 复用 Actor.raw; trans: 预留译文). 空集 = 全部强制刷新",
    )


class ActorSiteBackfillRequest(BaseModel):
    """(fork) 对存量演员补抓某几个资料站: 库里这位演员还没有该站快照的才排 (期限内答过「没有」的不排), 每位一条只请求这个站的演员刮削."""

    sites: list[str] = Field(min_length=1, description="要补抓的演员资料站 (站名, 须是已注册的资料来源)")
    only_with_works: bool = Field(default=True, description="只补库里有作品的演员; 关闭则含没有作品的")


class ActorSiteBackfillResponse(BaseModel):
    queued: dict[str, int] = Field(description="站 -> 排了几位演员 (没有该站快照、期限内也没答过没有的演员数)")


class ActorRecomputeRequest(BaseModel):
    """(fork) 演员按当前规则离线重算: 不联网, 只用库里各站快照."""

    only_with_works: bool = Field(default=False, description="只重算库里有作品的演员; 默认全部演员")


class ActorRecomputeResponse(BaseModel):
    queued: int = Field(description="排了离线演员刮削的演员数 (含复用已排队任务的)")


class ActorLocksRequest(BaseModel):
    """整体替换锁定字段集合."""

    model_config = ConfigDict(extra="forbid")  # (fork) 写错键名回 422, 不按「没给」执行

    fields: list[ActorField] = Field(default_factory=list, description="锁定的字段集合; 空集解除全部锁定")


class ActorBatchAction(StrEnum):
    """演员批量动作; 全部幂等. 新增动作时 ``ActorBatchResponse`` 的字段按动作解释."""

    FAVORITE = "favorite"
    UNFAVORITE = "unfavorite"
    CLEAR_PERSON = "clear_person"


class ActorBatchRequest(BaseModel):
    """对一批演员执行同一动作; 重复 id 去重, 计数以去重后的条目数为准.

    动作信封只有一个 ``ids``: 需要额外参数的动作 (性别的目标值、用户标签的标签 id) 不走这里,
    仍留在各自的端点上.
    """

    ids: list[int] = Field(min_length=1, max_length=1000, description="演员 ID 列表; 上限防 SQLite 绑定变量超限")
    action: ActorBatchAction = Field(
        description="favorite 置为已收藏, unfavorite 置为未收藏, clear_person 清空人物档案; 三者均幂等"
    )


class ActorBatchResponse(BaseModel):
    """批量动作的结果计数, 字段按 action 解释; 未定义的结果恒为空."""

    changed: int = 0
    """favorite / unfavorite: 收藏位发生写入的演员数."""
    unchanged: int = 0
    """favorite / unfavorite: 已处于目标态的演员数."""
    cleared: int = 0
    """clear_person: 清空人物档案的演员数."""
    missing: int = 0
    """不存在的演员 id 数."""
    skipped: int = 0
    """请求内重复的演员 id 数; 已去重."""


class ActorUserTagsRequest(BaseModel):
    ids: list[int] = Field(min_length=1, max_length=1000, description="演员 ID 列表")
    user_tag_ids: list[int] = Field(min_length=1, max_length=1000, description="用户标签 ID 列表")
    action: Literal["attach", "detach"] = Field(description="attach 为并入, detach 为移除; 两者均幂等")


class ActorGenderBatchRequest(BaseModel):
    """批量把同一性别写给一组演员; 写入字段按 MANUAL 语义加锁."""

    ids: list[int] = Field(min_length=1, max_length=1000, description="演员 ID 列表; 上限防 SQLite 绑定变量超限")
    gender: ActorGender = Field(description="统一写入的性别")


class ActorGenderBatchResponse(BaseModel):
    updated: int = Field(description="实际写入的演员数")
    missing: int = Field(description="不存在的演员 id 数")


class CropAvatarRequest(CropBoxRequest):
    """从当前主图按像素框裁切头像 (相对 image_urls[0] 当前本地文件像素; 含就地超分后尺寸)."""


if TYPE_CHECKING:
    type ActorUpdateRequest = Actor

# 外部可写字段: 排除主键/展示名/时间戳, 仅刮削写入的 raw/field_sources 与锁列.
# aliases 不是 DB 列 (行化后经由 ActorAlias), 经 extra_fields 显式纳入可写字段.
ActorUpdateRequest = create_partial_model(
    Actor,
    ignore_fields=("id", "name", "created_at", "updated_at", "raw", "field_sources", "locked_fields"),
    partial_cls_name="ActorUpdateRequest",
    extra_fields={"aliases": Annotated[list[str], Field(description="别名行 (保序), 整表替换")]},
)

__all__ = [
    "ActorGenderBatchRequest",
    "ActorGenderBatchResponse",
    "ActorListResponse",
    "ActorLocksRequest",
    # (fork)
    "ActorOverviewSourceResponse",
    "ActorOverviewTranslationResponse",
    "ActorResponse",
    "ActorScrapeRequest",
    "ActorUpdateRequest",
]
