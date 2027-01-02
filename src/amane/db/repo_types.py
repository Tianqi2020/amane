import hashlib
import json
from collections.abc import Collection, Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime
from enum import StrEnum
from typing import TYPE_CHECKING, Any, Literal, NamedTuple, TypedDict

from pydantic import BaseModel, Field, ValidationInfo, field_validator, model_validator
from sqlalchemy import UnaryExpression, and_, asc, desc, exists, func, literal, or_
from sqlalchemy.sql.elements import ColumnElement
from sqlmodel import col, select
from sqlmodel.sql.expression import SelectOfScalar

from ..enums import (
    ActorGender,
    DownloadableResource,
    LibraryAutomation,
    LibraryIngest,
    LibrarySeriesKind,
    LinkMode,
    MoveMode,
)
from ..parsing import ContentType, CopyFile, Mosaic, StereoFormat
from ..utils.dates import normalize_calendar_date
from .models import (
    ActorOverviewFilter,
    ActorSortField,
    DuplicateResolution,
    FacetDedupReview,
    FacetDedupSource,
    FacetKind,
    FacetRuleAction,
    FacetRuleOrigin,
    FacetSortField,
    MediaFile,
    MediaFileStatus,
    MediaSortField,
    Metadata,
    MetadataSortField,
    RoutineType,
    SortOrder,
    TagTranslation,
    Task,
    TaskSortField,
    has_subtitle_predicate,
)

if TYPE_CHECKING:
    from sqlalchemy.orm import Mapped


def _utcnow() -> datetime:
    return datetime.now(UTC)


# 显式枚举 → Column. 禁止 getattr 反射: 类型检查须能验证列存在;
# 新增枚举值未映射须 KeyError, 禁止静默. FILE_COUNT 无对应列, 见 _metadata_primary_order. SCORE 取个人评分, 为空时取综合评分 (与 `Metadata.score` 同口径), 无评分的行键为 NULL, 不被排除.
_METADATA_SORT_COLUMNS: dict[MetadataSortField, Mapped[Any] | ColumnElement[Any]] = {
    MetadataSortField.NUMBER: col(Metadata.number),
    MetadataSortField.TITLE: col(Metadata.title),
    MetadataSortField.STUDIO: col(Metadata.studio),
    MetadataSortField.RELEASE: col(Metadata.release),
    MetadataSortField.CREATED_AT: col(Metadata.created_at),
    MetadataSortField.UPDATED_AT: col(Metadata.updated_at),
    MetadataSortField.SCORE: func.coalesce(col(Metadata.user_rating), col(Metadata.rating)),
}

_MEDIA_SORT_COLUMNS: dict[MediaSortField, Mapped[Any]] = {
    MediaSortField.NUMBER: col(MediaFile.number),
    MediaSortField.PATH: col(MediaFile.path),
    MediaSortField.STATUS: col(MediaFile.status),
    MediaSortField.SIZE: col(MediaFile.size),
    MediaSortField.CREATED_AT: col(MediaFile.created_at),
    MediaSortField.UPDATED_AT: col(MediaFile.updated_at),
}

_TASK_SORT_COLUMNS: dict[TaskSortField, Mapped[Any]] = {
    TaskSortField.TYPE: col(Task.type),
    TaskSortField.STATUS: col(Task.status),
    TaskSortField.PRIORITY: col(Task.priority),
    TaskSortField.CREATED_AT: col(Task.created_at),
    TaskSortField.STARTED_AT: col(Task.started_at),
    TaskSortField.FINISHED_AT: col(Task.finished_at),
}


def _order_clause[T](column: Mapped[T] | ColumnElement[T], order: SortOrder) -> UnaryExpression[T]:
    # 用列上的方法而非独立函数: 后者返回 OrderByList | UnaryExpression, 收窄不掉.
    return column.asc() if order == SortOrder.ASC else column.desc()


def _metadata_file_count_expr() -> ColumnElement[int]:
    return (
        select(func.count())
        .select_from(MediaFile)
        .where(col(MediaFile.metadata_id) == col(Metadata.id))
        .correlate(Metadata)
        .scalar_subquery()
    )


def _metadata_primary_order(
    sort_by: MetadataSortField,
    order: SortOrder,
    *,
    random_seed: int | None = None,
) -> ColumnElement[Any]:
    """FILE_COUNT 无对应列, 改用计算表达式; RANDOM 的键由种子决定, 与升降序无关."""
    if sort_by is MetadataSortField.FILE_COUNT:
        expr: ColumnElement[Any] = _metadata_file_count_expr()
    elif sort_by is MetadataSortField.RANDOM:
        if random_seed is None:
            raise ValueError("random 排序缺少种子")
        return _metadata_random_order(random_seed)
    else:
        return _order_clause(_METADATA_SORT_COLUMNS[sort_by], order)
    return asc(expr) if order == SortOrder.ASC else desc(expr)


_RANDOM_KEY_SPACE = 1000003
"""排序键的周期. 平方让像只有约一半, 条目数超过 (周期 + 1) / 2 时开始碰撞, 碰撞的条目按 id 次序相邻."""

_RANDOM_MIX = 0x9E3779B1
"""乘法散列常数 2^32/φ, 用于把 id 铺开到键空间."""


def _random_seed_fraction(seed: int) -> float:
    """把种子映射成 (0, 1) 的小数.

    用摘要而非 random.Random: 整数播种不在 Python 的稳定性承诺内, 版本升级后一旦改变,
    同一地址的种子会给出不同顺序, 翻页稳定随之失效.
    """
    digest = hashlib.blake2b(seed.to_bytes(4, "big"), digest_size=8).digest()
    return int.from_bytes(digest, "big") / 2**64


def _metadata_random_order(seed: int) -> ColumnElement[Any]:
    """按种子给每条固定一个伪随机键: 同一地址翻页稳定, 换种子即换顺序.

    键取 f(id) 与种子小数之积的小数部分. f 先把 id 压进固定键空间再散列, 键的精度不随 id
    增长, 片库变大不会让排序退化.

    键是周期函数, 条目数超过 _RANDOM_KEY_SPACE 后开始碰撞; 这是置换而非均匀抽样,
    需要无偏抽样的场景不能依赖它. 同键的行由调用方追加的 id 次序兜底.

    键没有索引, 每次都要算出全表再排序, offset 越大跳过越多, 深页因此明显变慢,
    见 docs/dev/api.md.
    """
    spread = (col(Metadata.id).op("%")(literal(_RANDOM_KEY_SPACE)) * literal(_RANDOM_MIX)).op("%")(
        literal(_RANDOM_KEY_SPACE)
    )
    key = (spread * spread).op("%")(literal(_RANDOM_KEY_SPACE))
    scaled = key * literal(_random_seed_fraction(seed))
    return asc(scaled - func.floor(scaled))


def _metadata_has_files_clause(*, has_files: bool) -> ColumnElement[bool]:
    file_exists = exists().where(col(MediaFile.metadata_id) == col(Metadata.id))
    return file_exists if has_files else ~file_exists


def _media_file_entry_type_predicate(content_type: ContentType) -> ColumnElement[bool]:
    """文件列表按类型筛的是所属条目, 未绑定条目的文件不命中任何类型."""
    return exists().where(col(Metadata.id) == col(MediaFile.metadata_id), col(Metadata.content_type) == content_type)


def _media_file_mosaic_predicate(mosaic: Mosaic) -> ColumnElement[bool]:
    """(fork) 按生效标记筛文件, 口径同 ``parsing.effective_mosaic``: 有码条目上记的无码算破解. 空值安全."""
    stored = col(MediaFile.mosaic).is_(mosaic)
    censored_entry = _media_file_entry_type_predicate(ContentType.CENSORED)
    if mosaic is Mosaic.CRACKED:
        return or_(stored, and_(col(MediaFile.mosaic).is_(Mosaic.UNCENSORED), censored_entry))
    if mosaic is Mosaic.UNCENSORED:
        return and_(stored, ~censored_entry)
    return stored


def _media_file_uncensored_predicate() -> ColumnElement[bool]:
    """文件视角的无码: 所属条目类型为无码, 或这一份文件带无码标记 (有码条目上的不算, 按破解).

    两侧都要空值安全: ``mosaic`` 可空, 用 ``=`` 时 NULL 参与 ``OR`` 会让整个条件求值为 NULL, 取反后把没有标记
    的文件一起排除; 子查询写成 ``IN`` 时未绑定条目 (``metadata_id IS NULL``) 同样求值为 NULL.
    """
    entry_uncensored = exists().where(
        col(Metadata.id) == col(MediaFile.metadata_id), col(Metadata.content_type) == ContentType.UNCENSORED
    )
    return or_(_media_file_mosaic_predicate(Mosaic.UNCENSORED), entry_uncensored)


def _apply_media_phase_filters(
    stmt: SelectOfScalar[MediaFile],
    *,
    has_subtitle: bool | None = None,
    mosaic: Mosaic | None = None,
    uncensored: bool | None = None,
    definition: str | None = None,
    content_type: ContentType | None = None,
) -> SelectOfScalar[MediaFile]:
    """None 表示该相位不过滤; content_type 按所属条目筛."""
    if has_subtitle is not None:
        flag = has_subtitle_predicate()
        stmt = stmt.where(flag if has_subtitle else ~flag)
    if mosaic is not None:
        stmt = stmt.where(_media_file_mosaic_predicate(mosaic))
    if uncensored is not None:
        flag = _media_file_uncensored_predicate()
        stmt = stmt.where(flag if uncensored else ~flag)
    if definition is not None:
        stmt = stmt.where(col(MediaFile.definition) == definition)
    if content_type is not None:
        stmt = stmt.where(_media_file_entry_type_predicate(content_type))
    return stmt


def _metadata_linked_file_exists(*extra: ColumnElement[bool]) -> ColumnElement[bool]:
    return exists().where(col(MediaFile.metadata_id) == col(Metadata.id), *extra)


def _metadata_mosaic_predicate(mosaic: Mosaic) -> ColumnElement[bool]:
    """(fork) 条目按文件的生效标记筛, 口径同 ``parsing.effective_mosaic``."""
    stored = _metadata_linked_file_exists(col(MediaFile.mosaic) == mosaic)
    censored = col(Metadata.content_type) == ContentType.CENSORED
    if mosaic is Mosaic.CRACKED:
        return or_(stored, and_(censored, _metadata_linked_file_exists(col(MediaFile.mosaic) == Mosaic.UNCENSORED)))
    if mosaic is Mosaic.UNCENSORED:
        return and_(~censored, stored)
    return stored


def _metadata_uncensored_predicate() -> ColumnElement[bool]:
    """条目无码: 类型为无码, 或存在带无码标记的文件 (有码条目上的不算, 按破解). 没有挂载文件也成立."""
    return or_(col(Metadata.content_type) == ContentType.UNCENSORED, _metadata_mosaic_predicate(Mosaic.UNCENSORED))


def _facet_primary_order(sort_by: FacetSortField, order: SortOrder, *, name_col: Any, count_expr: Any) -> Any:
    primary = name_col if sort_by == FacetSortField.NAME else count_expr
    return asc(primary) if order == SortOrder.ASC else desc(primary)


class FacetItem(BaseModel):
    id: int
    name: str
    count: int
    #: 不支持收藏的分类恒为假.
    is_favorite: bool = False
    #: (fork, 12-21 系列门槛) 仅系列: 系列还没激活 (本库没弃置的影片只有 1 部, 「1 部, 未成系列」); 别的分类恒为假.
    inactive: bool = False
    #: (fork) 仅演员搜索: 展示名对不上搜索词时, 是靠哪个别名或中文名找到的.
    matched_name: str | None = None


class FacetRename(BaseModel):
    """一次改名或合并里某个实体名字的变化."""

    kind: FacetKind
    old: str
    new: str
    extra: list[str] = Field(default_factory=list)
    """仅标签: 旧名拆成多个时, 紧随新名一并写进 NFO 的其余名字 (已有的不重复写)."""


class MetadataFacetChange(BaseModel):
    """一部影片在某个分类上的真值变化; 标量分类各取至多一个元素的列表."""

    metadata_id: int
    before: list[str]
    after: list[str]


class RuleChange(BaseModel):
    """一条治理规则 (按 kind + 来源名) 的一次变化; ``None`` 表示没有这条规则."""

    source_name: str
    before_action: FacetRuleAction | None = None
    before_target: str | None = None
    before_origin: FacetRuleOrigin | None = None
    """(fork) 改前的出处与依据; 旧记录没有."""
    before_evidence: dict[str, Any] | None = None
    before_source_key: str | None = None
    after_action: FacetRuleAction | None = None
    after_target: str | None = None


class MovedActorProtections(BaseModel):
    """(fork, 审查第 5 轮) 合并时从被并方改挂到留下那位的用户决定 (``repos/actor_protections.py``); 撤销合并时还回去."""

    corrections: list[dict[str, Any]] = Field(default_factory=list)
    """还原过的与现行手填编号的 ``actor_corrections`` 行."""
    trusted_sites: list[dict[str, Any]] = Field(default_factory=list)
    added_sites: list[str] = Field(default_factory=list)
    """``trusted_sites`` 里留下那位原来没有、这次加上的."""


class FacetChange(BaseModel):
    """改名 / 合并的结果: 实体项, 以及受影响影片与名字变化 (撤销与同步 NFO 要用)."""

    item: FacetItem | None = None
    renames: list[FacetRename] = Field(default_factory=list)
    changes: list[MetadataFacetChange] = Field(default_factory=list)
    relinked: list[MetadataFacetChange] = Field(default_factory=list)
    """(fork) 名单 / 标签文字没变 (锁住的、按别名挂着的) 而关联行被改到合并后实体的影片; 只给撤销重建关联行用."""
    aliased: list[str] = Field(default_factory=list)
    """爬取侧分类: 写成指向目标的别名规则的来源名."""
    added_aliases: list[str] = Field(default_factory=list)
    """演员: 并入目标的别名行."""
    source_aliases: dict[str, list[str]] = Field(default_factory=dict)
    """演员: 被并掉的演员展示名 → 它原来的别名 (撤销时挂回去)."""
    actor_protections: dict[str, MovedActorProtections] = Field(default_factory=dict)
    """(fork) 演员: 被并掉的演员展示名 → 改挂到目标的用户决定."""
    rule_changes: list[RuleChange] = Field(default_factory=list)
    """爬取侧分类: 本次写下或改写的规则, 按发生顺序 (撤销时倒着还原)."""
    table_translation: str | None = None
    """(fork) 标签改名同时写译名表时 (``move_library_tag`` 的 ``add_translation``): 表里这一原文现在的译名."""

    @property
    def metadata_ids(self) -> list[int]:
        return [change.metadata_id for change in self.changes]


class TagTranslationChange(BaseModel):
    """改一行标签译名的结果: 该行、旧译名, 以及库里标签随之改名或合并的变化 (库里没有旧译名的标签时为空)."""

    item: TagTranslation
    old: str
    old_manual: bool = False
    """(fork) 改动前的手改标记, 和 ``old`` 一样在写事务里读."""
    facet: FacetChange | None = None


@dataclass(frozen=True)
class MechanicalTagTranslation:
    """一行可清理的自动译名."""

    id: int
    source: str
    translated: str


@dataclass(frozen=True)
class TagFilmRaw:
    """一部影片的标签真值, 以及各刮削站点原始快照里的标签原文."""

    metadata_id: int
    tags: list[str]
    number: str = ""
    genre_codes: list[tuple[str, str]] = field(default_factory=list)
    """``raw.javlibrary.genre_codes``: 作品页的 (类别代码, 名字); 老数据没有这个字段时为空."""
    makers: list[str] = field(default_factory=list)
    """这部片的片商与发行商 (有值的): 标签与它们同名 (站点把厂牌写进分类) 的不是影片类型, 见 ``parsing/generated_tags.is_maker_tag``."""
    online_raw_tags: list[str] = field(default_factory=list)
    """(fork) 各在线来源快照里的标签原文. 不含旧 NFO 快照 (``local_nfo``): 它不能当判定依据, 这里也不提供含它的字段."""
    source_raw_tags: list[str] = field(default_factory=list)
    """(fork) 标签字段当前取的那一站 (``field_sources["tags"]``) 快照里的原文; 来源是旧 NFO / 手改时为空."""


@dataclass(frozen=True)
class GenreReviewDraft:
    """一个待记成待判映射的名字: 落库后的名字, 它的原文 (名字经翻译才不同), 建议的类别."""

    name: str
    raw: str | None = None
    code: str | None = None
    reason: str = ""


@dataclass(frozen=True)
class GenreEvidence:
    """判定一个未知标签用的证据."""

    originals: list[str]
    """译名表里以它为译名的原文."""
    sample_films: list[str]
    """挂这个标签的影片样本: 番号与标题."""
    co_tags: list[str]
    """同片常见的其它标签."""


class FacetDedupEntity(BaseModel):
    """查重要比较的一个实体: 名字、比对键、影片数与常见番号前缀."""

    id: int
    name: str
    match_key: str
    count: int
    prefixes: list[str] = Field(default_factory=list)


class FacetProfile(BaseModel):
    """一个查重名字的手头证据 (送大模型用): 片商 / 厂牌分布、DMM 系列编号、作品年份范围."""

    studios: list[tuple[str, int]] = Field(default_factory=list)
    """出现最多的片商 (制作商) 与影片数."""
    publishers: list[tuple[str, int]] = Field(default_factory=list)
    """出现最多的厂牌 (发行商) 与影片数."""
    series_ids: list[str] = Field(default_factory=list)
    """DMM / r18dev 快照里这些影片给的 DMM 系列编号."""
    year_min: int | None = None
    year_max: int | None = None

    def render(self) -> str:
        parts: list[str] = []
        if self.studios:
            parts.append("片商 " + ",".join(f"{n}({c})" for n, c in self.studios))
        if self.publishers:
            parts.append("厂牌 " + ",".join(f"{n}({c})" for n, c in self.publishers))
        if self.series_ids:
            parts.append("DMM系列编号 " + ",".join(self.series_ids))
        if self.year_min is not None:
            parts.append(f"年份 {self.year_min}" + (f"-{self.year_max}" if self.year_max != self.year_min else ""))
        return "; ".join(parts)


class FacetNameFilm(BaseModel):
    """某个写法出现的一部影片, 以及这个写法的来源."""

    id: int
    number: str
    sources: list[str]
    """给出该写法的站点 (去掉语言后缀, 旧 NFO 为 ``local_nfo``)."""
    exact: bool
    """True: 来源是各站原始快照里逐字出现这个写法 (或会被别名规则 / 译名改写成它的原文) 的站点; False: 快照里没找到, 退回该字段的主取值站."""


class FacetNameSources(BaseModel):
    """某个写法的信息来源: 各站点涉及的影片数, 以及前若干部影片."""

    total: int
    sources: dict[str, int]
    inferred_sources: dict[str, int]
    films: list[FacetNameFilm]


PENDING_EVIDENCE_KEY = "evidence"
"""(fork, 审查第 3 轮) 待审行 ``affected`` 里的键: 这一对的各条证据 ``[{"source", "reason"}]``, 第一条就是行上的来源; 只有一条时不记."""

BATCH_HOLD_KEY = "batch_hold"
"""待审行 ``affected`` 里记「不进建议批量确认」原因的键 (``FacetGroupDraft.batch_hold``)."""

NAMESAKE_KEY = "namesake"
"""(fork) 待审行 ``affected`` 里的键: 这一行是凭单人片署名投票提的 (``FacetGroupDraft.namesake``), 重审时票没了就撤回."""


class FacetGroupDraft(BaseModel):
    """一组待记录的重名 (还没有审核行)."""

    kind: FacetKind
    names: list[str]
    suggested_canonical: str | None = None
    confidence: float | None = None
    reason: str = ""
    source: FacetDedupSource
    batch_hold: str = ""
    """(fork) 原自动合并的护栏命中 (``pruned`` / ``variant`` / ``studio`` / ``id`` / ``declined`` / ``readings``): 非空时这组不进「建议批量确认」, 界面显示原因; 存在待审行的 ``affected['batch_hold']``."""
    namesake: bool = False
    """(fork) 凭单人片署名投票提的 (``handlers/actor_cast_namesake.py``); 存在待审行的 ``affected[NAMESAKE_KEY]``."""


class TagTranslationSnapshot(BaseModel):
    """一行标签译名在被改动之前的值 (撤销重名合并时按它还原)."""

    id: int
    translated: str
    manual: bool


class ActorSourceArchive(BaseModel):
    """被并掉的演员合并前的整行与会随它级联删除的关联行 (JSON 形式, 撤销时按它建回)."""

    row: dict[str, Any]
    aliases: list[str] = Field(default_factory=list)
    identity_records: list[dict[str, Any]] = Field(default_factory=list)
    field_reviews: list[dict[str, Any]] = Field(default_factory=list)
    corrections: list[dict[str, Any]] = Field(default_factory=list)
    performer_flags: list[dict[str, Any]] = Field(default_factory=list)
    overview_translations: list[dict[str, Any]] = Field(default_factory=list)  # (fork) 简介译文也随级联删除, 一并存档
    user_tags: list[dict[str, Any]] = Field(default_factory=list)  # (fork)
    site_ids: list[dict[str, Any]] = Field(default_factory=list)  # (fork)
    push_marks: list[dict[str, Any]] = Field(default_factory=list)  # (fork)
    site_retries: list[dict[str, Any]] = Field(default_factory=list)  # (fork)


class ActorFieldChange(BaseModel):
    """合并改了主实体的某个字段: 合并前与合并后的值 (JSON 形式)."""

    before: Any = None
    after: Any = None


class ActorMergeArchive(BaseModel):
    """演员合并的存档 (Q185 ``ACTOR_DUP_MERGE``): 撤销时据此把双方还原到合并前."""

    target_row: dict[str, Any] = Field(default_factory=dict)
    """主实体合并前的整行."""
    target_changes: dict[str, ActorFieldChange] = Field(default_factory=dict)
    """合并改动了的主实体字段; 撤销时只还原现值仍等于合并后值的字段 (之后又被改过的不动)."""
    sources: list[ActorSourceArchive] = Field(default_factory=list)
    target_added_tags: list[int] = Field(default_factory=list)
    """(fork) 合并带给主实体的用户标签; 撤销时收回."""


class FacetEntityRows(BaseModel):
    """(fork) 影片分类合并前各实体的整行与系列清单关联 (JSON 形式), 见 ``repos/facet_merge_rows.py``."""

    target: dict[str, Any]
    sources: list[dict[str, Any]] = Field(default_factory=list)
    links: list[dict[str, Any]] = Field(default_factory=list)
    target_link_after: dict[str, Any] | None = None


class MergeRecord(BaseModel):
    """一次重名合并留下的撤销依据 (存进 ``FacetDedupReview.affected``)."""

    canonical: str
    sources: list[str]
    """被并掉的名字; 自填新名时含改名前的原名."""
    renamed_from: str | None = None
    """标准名是新名字时, 被改名的实体原来的名字."""
    changes: list[MetadataFacetChange] = Field(default_factory=list)
    relinked: list[MetadataFacetChange] = Field(default_factory=list)
    """(fork) 见 ``FacetChange.relinked``."""
    rule_changes: list[RuleChange] = Field(default_factory=list)
    added_aliases: list[str] = Field(default_factory=list)
    source_aliases: dict[str, list[str]] = Field(default_factory=dict)
    translation_rows: list[TagTranslationSnapshot] = Field(default_factory=list)
    """标签: 合并后译名表里跟着改名的行改动前的值; 合并时的译名表跟随结束后才写入."""
    actor_archive: ActorMergeArchive | None = None
    """演员: 合并前双方的存档 (只有要求存档的合并才有, 见 ``merge_facet_group(archive_actors=True)``); 撤销按它还原."""
    actor_protections: dict[str, MovedActorProtections] = Field(default_factory=dict)
    """(fork) 演员: 被并掉的名字 → 合并时改挂走的用户决定 (还原过的值、手填编号、可信站); 撤销时还回去."""
    series_activated: dict[str, datetime] = Field(default_factory=dict)
    """(fork) 系列: 被并掉的名字合并前的激活时间 (没激活的不记); 撤销时建回的实体带上它 (激活只升不降)."""
    entity_rows: FacetEntityRows | None = None
    """(fork) 影片分类: 合并前的实体整行; 撤销时照它放回编号、收藏."""


class UndoConflictError(ValueError):
    """合并之后相关规则又被改过, 无法自动撤销; 消息直接给用户看."""


@dataclass(frozen=True)
class FacetGroupMerge:
    """合并一组重名的结果."""

    review: FacetDedupReview
    change: FacetChange


@dataclass(frozen=True)
class FacetUndo:
    """撤销一次重名合并的结果."""

    review: FacetDedupReview
    restored: list[MetadataFacetChange]
    skipped: int
    """真值已被别处再改过, 没有改回的影片数."""
    skipped_fields: list[str] = field(default_factory=list)
    """演员: 合并改过、之后又被改过因此没有还原的主实体字段."""
    skipped_groups: list[str] = field(default_factory=list)
    """演员: 整组没有还原的字段组 (资料来源组: provider_ids / raw / source_urls / image_urls)."""
    name_conflicts: list[str] = field(default_factory=list)
    """演员: 存档里的实体没能建回, 因为演员库里已有同名实体 (名字)."""


class MetadataMatchGroup(StrEnum):
    ACTOR = "actor"
    DIRECTOR = "director"
    TAG = "tag"
    USER_TAG = "user_tag"


class ActorBrowseItem(BaseModel):
    """列表行不含简介/别名/源字典; 那些字段仅详情填充."""

    id: int
    name: str
    count: int
    aliases: list[str] = []
    gender: ActorGender = ActorGender.UNKNOWN
    birthday: str | None = None
    birthplace: str | None = None
    height: int | None = None
    bust: int | None = None
    waist: int | None = None
    hip: int | None = None
    cup: str | None = None
    overview: str | None = None
    tagline: str | None = None
    image_urls: list[str] = []
    provider_ids: dict[str, str] = {}
    source_urls: dict[str, str] = {}
    field_sources: dict[str, str] = {}
    updated_at: datetime | None = None


class ActorBrowseParams(BaseModel):
    @property
    def filmless_mode(self) -> Literal["hide", "include", "only"]:
        """生效的三态: ``filmless`` 优先, 没给时按旧参数 ``include_filmless`` (兼容)."""
        if self.filmless is not None:
            return self.filmless
        return "include" if self.include_filmless else "hide"

    search: str | None = None
    offset: int = Field(default=0, ge=0)
    limit: int = Field(default=50, ge=1, le=1000)
    sort_by: ActorSortField = ActorSortField.NAME
    order: SortOrder = SortOrder.ASC
    has_person: bool | None = Field(default=None, description="是否已有人物标量/简介")
    has_image: bool | None = Field(default=None, description="是否已有头像 URL")
    # (fork) 隐藏零作品演员: 后端默认保持上游行为 (列出全部), 演员列表页前端默认传 false.
    include_filmless: bool = Field(
        default=True, description="是否包含没有任何关联影片的演员; 为 false 时只返回至少关联一部影片的演员"
    )
    filmless: Literal["hide", "include", "only"] | None = Field(
        default=None,
        description="没有任何关联影片的演员: hide 不列出 / include 一并列出 / only 只列出这些; 给了就盖过 include_filmless",
    )
    no_info: Literal["hide", "include", "only"] | None = Field(
        default=None,
        description="(fork) 没有任何人物信息 (人物标量 / 简介都空, 性别也未知) 的演员: include 不限 (默认) / only 只列出这些 / hide 不列出; 与 has_person 同时给时都要满足",
    )
    no_image: Literal["hide", "include", "only"] | None = Field(
        default=None,
        description="(fork) 没有头像的演员: include 不限 (默认) / only 只列出这些 / hide 不列出; 与 has_image 同时给时以这个新参数为准",
    )
    unknown_gender: Literal["hide", "include", "only"] | None = Field(
        default=None,
        description="(fork) 性别未知的演员: include 不限 (默认, 仍受 gender 多选限制) / only 只列出性别未知的 (盖过 gender 多选) / hide 不列出",
    )
    gender: list[ActorGender] | None = Field(default=None, description="性别多选 (可重复)")
    birthday_min: str | None = Field(default=None, description="生日下界 YYYY-MM-DD")
    birthday_max: str | None = Field(default=None, description="生日上界 YYYY-MM-DD")
    height_min: int | None = Field(default=None, ge=0, description="身高下界 cm")
    height_max: int | None = Field(default=None, ge=0, description="身高上界 cm")
    bust_min: int | None = Field(default=None, ge=0, description="胸围下界 cm")
    bust_max: int | None = Field(default=None, ge=0, description="胸围上界 cm")
    waist_min: int | None = Field(default=None, ge=0, description="腰围下界 cm")
    waist_max: int | None = Field(default=None, ge=0, description="腰围上界 cm")
    hip_min: int | None = Field(default=None, ge=0, description="臀围下界 cm")
    hip_max: int | None = Field(default=None, ge=0, description="臀围上界 cm")
    cup_min: str | None = Field(default=None, description="罩杯下界 (字母序, 大小写不敏感)")
    cup_max: str | None = Field(default=None, description="罩杯上界")
    birthplace: str | None = Field(default=None, description="出生地包含匹配")
    ids: list[int] | None = Field(default=None, description="限制为这些演员主键")
    user_tag_ids: list[int] | None = Field(default=None, description="按用户标签筛选")
    user_tag_match: Literal["all", "any"] = Field(default="all", description="用户标签组内匹配方式")
    overview_translation: ActorOverviewFilter | None = Field(
        default=None,
        description="按简介翻译状态筛选: ok 已翻译, failed 翻译失败, skipped 无需翻译, pending 有简介但还没处理过",
    )
    saved_query_id: int | None = Field(
        default=None, description="Saved query preset id; AND with other filters via SQL subquery"
    )
    favorite: bool = Field(
        default=False,
        description="(fork) 只列出收藏的演员; 路由换成 id 子查询 (见 api/support/feature_tags.py), repository 不读它",
    )

    @field_validator("search", "birthplace", mode="before")
    @classmethod
    def _strip_blank(cls, value: object) -> object:
        if isinstance(value, str):
            text = value.strip()
            return text or None
        return value

    @field_validator("birthday_min", "birthday_max", mode="after")
    @classmethod
    def _normalize_birthday(cls, value: str | None, info: ValidationInfo) -> str | None:
        if value is None:
            return None
        normalized = normalize_calendar_date(value)
        if normalized is None:
            raise ValueError(f"{info.field_name} must be YYYY-MM-DD")
        return normalized

    @field_validator("cup_min", "cup_max", mode="after")
    @classmethod
    def _normalize_cup(cls, value: str | None) -> str | None:
        if value is None:
            return None
        text = value.strip().upper()
        return text or None

    @field_validator("gender", mode="after")
    @classmethod
    def _dedupe_gender(cls, value: list[ActorGender] | None) -> list[ActorGender] | None:
        if not value:
            return None
        return list(dict.fromkeys(value))

    @model_validator(mode="after")
    def _reject_inverted_ranges(self) -> ActorBrowseParams:
        def inverted_str(lo: str | None, hi: str | None) -> bool:
            return lo is not None and hi is not None and lo > hi

        def inverted_int(lo: int | None, hi: int | None) -> bool:
            return lo is not None and hi is not None and lo > hi

        checks: tuple[tuple[str, bool], ...] = (
            ("birthday", inverted_str(self.birthday_min, self.birthday_max)),
            ("height", inverted_int(self.height_min, self.height_max)),
            ("bust", inverted_int(self.bust_min, self.bust_max)),
            ("waist", inverted_int(self.waist_min, self.waist_max)),
            ("hip", inverted_int(self.hip_min, self.hip_max)),
            ("cup", inverted_str(self.cup_min, self.cup_max)),
        )
        for name, bad in checks:
            if bad:
                raise ValueError(f"{name}_min must be <= {name}_max")
        return self


USER_RATING_MAX = 10.0


def check_user_rating(value: object) -> None:
    """个人评分须为 0 到 10 的有限数值 (None 表示清空, 合法); 违反时抛 ``ValueError`` 并说明原因."""
    if value is None:
        return
    if isinstance(value, bool) or not isinstance(value, int | float):
        raise ValueError(f"个人评分必须是 0 到 {USER_RATING_MAX:g} 之间的数字, 收到 {value!r}")
    if not 0 <= value <= USER_RATING_MAX:
        raise ValueError(f"个人评分必须在 0 到 {USER_RATING_MAX:g} 之间, 收到 {value:g}")


class MetadataFields(TypedDict, total=False):
    title: str | None
    actors: list[str]
    studio: str | None
    publisher: str | None
    release: str | None
    release_physical: str | None
    release_digital: str | None
    runtime: int | None
    tags: list[str]
    series: str | None
    plot: str | None
    directors: list[str]
    poster_urls: list[str]
    thumb_urls: list[str]
    trailer_urls: list[str]
    extrafanart_urls: dict[str, list[str]]
    scores: dict[str, float]
    user_rating: float | None
    external_ids: dict[str, str]
    source_urls: dict[str, str]
    field_sources: dict[str, str]
    raw: dict[str, dict[str, object]]


@dataclass(frozen=True)
class DurationFacts:
    """一部影片的片长核对素材: 标称片长 (分钟) 与它所有文件."""

    runtime: int | None
    files: list[CopyFile]
    old_nfo_runtime: bool = False
    """(fork) 库里的标称片长只来自旧 NFO (这时 ``runtime`` 给 None)."""


@dataclass
class DurationSyncResult:
    """一次片长核对对审核记录的改动."""

    created: int = 0
    refreshed: int = 0
    cleared_files: list[int] = field(default_factory=list)
    """被撤掉的「片长不符」所在副本的全部文件 id (这些文件不再被门卡拦, 可补排整理)."""

    @property
    def cleared(self) -> int:
        return len(self.cleared_files)


@dataclass(frozen=True)
class DuplicateOutcome:
    """(fork) 删文件行同时结掉的重复审核: 与删行同一事务、同一条修改记录."""

    review_id: int
    resolution: DuplicateResolution
    label: str
    """修改记录标题里的处理方式."""
    path: str | None = None
    """移进回收目录后的位置 (被拦下的文件 / 库里已有的文件), 没动的一侧为空."""
    other_path: str | None = None


@dataclass(frozen=True)
class RemovedMediaFiles:
    """删掉的文件行: 删了几行, 以及它们删前挂的影片.

    删文件行会连带删掉挂在它上面的片长审核 (外键级联), 同一份副本剩下的分段要重新判, 否则门卡会放行.
    所以删 ``media_files`` 行的仓储方法都返回它, 调用方交给 ``handlers.duration_review.recheck_after_removal``.
    真值 = 至少删了一行 (沿用原先返回 bool 的写法).
    """

    count: int = 0
    metadata_ids: frozenset[int] = frozenset()

    def __bool__(self) -> bool:
        return self.count > 0


class MediaFileUpdates(TypedDict, total=False):
    path: str
    number: str | None
    oshash: str | None
    size: int | None
    duration: float | None
    codec: str | None
    status: MediaFileStatus
    metadata_id: int | None
    definition: str | None
    video_width: int | None
    video_height: int | None
    video_frame_rate: float | None
    stereo_format: StereoFormat | None
    has_external_subtitle: bool
    chinese_subtitle: bool | None
    subtitle_judgement: dict[str, object] | None
    file_marks_pending: bool
    mosaic: Mosaic | None


class LibraryUpdates(TypedDict, total=False):
    name: str
    path: str
    extra_paths: list[str] | None
    automation: LibraryAutomation
    auto_organize: bool
    ingest: LibraryIngest
    cloud_path: str | None
    recursive: bool
    patterns: list[str]
    move_mode: MoveMode
    video_template: str
    link_template: str | None
    link_mode: LinkMode
    strm_content_template: str | None
    thumb_template: str | None
    poster_template: str | None
    fanart_template: str | None
    extrafanart_template: str | None
    extrafanart_name_template: str | None
    nfo_template: str | None
    trailer_template: str | None
    subtitle_template: str | None
    subtitle_extensions: list[str]
    write_nfo: bool
    copy_resources: list[DownloadableResource]
    trailer_pattern: str
    blacklist_patterns: list[str]
    min_file_size: int
    series_kind: LibrarySeriesKind
    organize_target_id: int | None
    misfit_target_id: int | None
    organize_target_path: str | None
    """只写: 文件夹正好是某库的根就指向它, 否则自动建去向库; 空串或 null 清空."""
    misfit_target_path: str | None


class ScheduleUpdates(TypedDict, total=False):
    name: str | None
    cron: str
    cron_local: bool
    task_type: RoutineType
    payload: dict[str, object]
    enabled: bool
    last_run: datetime | None
    next_run: datetime | None


class FeedUpdates(TypedDict, total=False):
    name: str
    url: str
    group: str
    enabled: bool
    auto_enqueue: bool
    interval_seconds: int
    number_pattern: str | None
    content_type: ContentType | None
    use_cache: list[str]
    ignore_keywords: list[str]
    etag: str | None
    last_modified: str | None
    next_fetch_at: datetime | None
    last_fetched_at: datetime | None
    last_error: str | None
    last_enqueued: int


class ActorPersonFields(TypedDict, total=False):
    """人物可写字段; 不含 name/id."""

    aliases: list[str]
    gender: ActorGender
    birthday: str | None
    birthplace: str | None
    height: int | None
    bust: int | None
    waist: int | None
    hip: int | None
    cup: str | None
    overview: str | None
    tagline: str | None
    image_urls: list[str]
    provider_ids: dict[str, str]
    source_urls: dict[str, str]
    field_sources: dict[str, str]
    raw: dict[str, dict[str, object]]


class CommentUpdates(TypedDict, total=False):
    body: str


class SavedQueryUpdates(TypedDict, total=False):
    """查询预设的内容字段; 类型 / 归属 / 保留态不经此更新."""

    name: str
    description: str
    sql: str


class UserTagUpdates(TypedDict, total=False):
    name: str


class WriteMode(StrEnum):
    """Metadata / Actor 字段写入策略: ``AUTO`` 供自动刮削, ``MANUAL`` 供手动与助理写入.

    默认 ``AUTO``: 自动写入者漏传策略时只会未加锁, 不会误加锁.
    语义见 docs/dev/data-model.md「字段锁定」.
    """

    AUTO = "auto"
    MANUAL = "manual"


MANUAL_FIELD_SOURCE = "manual"
"""``Metadata.field_sources`` 里手动写入的字段记这个值 (用户经编辑接口 / 助理 / 人工审核改过): 重导解锁的判定据此认出人工改动 (见 ``user_evidence_fields``).
下一次对该字段的自动写入 (字段已解锁) 会把来源改回站点."""


def user_evidence_fields(
    user_locked_fields: Collection[str] | None,
    field_sources: Mapping[str, str] | None,
    manual_review_fields: Collection[str],
) -> set[str]:
    """有「用户动过」证据的字段名 (不论现在锁不锁): 用户记录 (``Metadata.user_locked_fields``)、``field_sources`` 记为手动、
    该字段有 ``MANUAL`` 判定行. 任一即可. 程序要改值或解锁之前都先看它: 有证据的锁是用户的, 程序不解开也不改值."""
    manual_sources = {name for name, source in (field_sources or {}).items() if source == MANUAL_FIELD_SOURCE}
    return {*(user_locked_fields or ()), *manual_sources, *manual_review_fields}


type UserTagLinkAction = Literal["attach", "detach"]

type UserTagScope = Literal["metadata", "actor"]
"""用户标签挂载的对象种类: 影片与演员两张同形关联表."""


class UserTagLinkResult(NamedTuple):
    """用户标签挂载/卸载的结果计数, 三个字段均以条目 id 为单位.

    ``changed`` 为至少一处挂载关系发生变更的条目数, ``unchanged`` 为已处于目标态的条目数,
    ``missing`` 为不存在的条目 id 数; 三者之和等于去重后的条目数.
    """

    changed: int
    unchanged: int
    missing: int


class FacetBatchResult(NamedTuple):
    """分类批量动作的结果计数, 三个字段均以条目 id 为单位.

    ``changed`` 为收藏位确实发生写入的条目数, ``unchanged`` 为已处于目标取值的条目数,
    ``missing`` 为不存在的条目 id 数; 三者之和等于去重后的条目数.
    """

    changed: int
    unchanged: int
    missing: int


def parse_genre_codes(value: object) -> list[tuple[str, str]]:
    """``raw.javlibrary.genre_codes`` (JSON 文本或已解析的列表) → ``[(代码, 名字)]``; 形状不对的项丢弃."""
    if isinstance(value, str):
        try:
            value = json.loads(value)
        except ValueError:
            return []
    if not isinstance(value, list):
        return []
    return [
        (item[0], item[1])
        for item in value
        if isinstance(item, list | tuple) and len(item) == 2 and all(isinstance(x, str) and x for x in item)
    ]
