from datetime import UTC, datetime
from enum import StrEnum
from pathlib import Path
from typing import Any, NoReturn

from sqlalchemy import BigInteger, Column, Index, String, Text, UniqueConstraint, event, exists, false, func, text
from sqlalchemy.engine import Connection
from sqlalchemy.orm import Mapped, Mapper
from sqlalchemy.sql.elements import ColumnElement
from sqlmodel import JSON, Field, SQLModel, col, select

from ..enums import (
    ActorGender,
    DownloadableResource,
    GenreMappingAction,
    GenreMappingOrigin,
    Language,
    LibraryAutomation,
    LibraryIngest,
    LibrarySeriesKind,
    LinkMode,
    MetadataField,
    MoveMode,
    TaskType,
    UnmaskDecisionAction,
)
from ..library import (
    DEFAULT_SUBTITLE_EXTENSIONS,
    DEFAULT_TRAILER_PATTERN,
    BlacklistPattern,
    MinFileSize,
    SubtitleExtensions,
    TrailerPattern,
)
from ..organize.path_templates import VIDEO_TEMPLATE_DEFAULT, ExtrafanartNameTemplate, PathTemplate
from ..organize.strm_content import StrmContentTemplate
from ..parsing import VR_TAGS, ContentType, Mosaic, StereoFormat, is_vr
from ..utils.name_key import match_key as compute_match_key
from ..utils.path import path_is_under
from ..utils.text import overview_source_hash


def _utcnow() -> datetime:
    return datetime.now(UTC)


# 用户取消的任务以 FAILED + 此错误文案落库; 统计时据此与真正的失败区分 (worker 同用此常量).
TASK_CANCEL_ERROR = "已由用户取消"
RESULT_REDO_KEY = "_redo"  # (fork) 部分没做成的任务: 「重做失败项」用的载荷
# (fork) 系统 / 线程 / 脚本取消 (API ``by=system``、resume、去重等) 写「已由系统取消」或「已由系统取消(原因)」; 与用户取消同样记 FAILED, 统计里都算「已取消」.
TASK_CANCEL_SYSTEM_ERROR = "已由系统取消"


def system_cancel_error(reason: str | None = None) -> str:
    """(fork) 系统取消的错误文案; 带原因时为「已由系统取消（原因）」."""
    reason = (reason or "").strip()
    return f"{TASK_CANCEL_SYSTEM_ERROR}（{reason}）" if reason else TASK_CANCEL_SYSTEM_ERROR


def is_cancel_error(error: str | None) -> bool:
    """(fork) 错误文案是否为取消 (用户或系统); 判断「取消、不算失败」一律走这里."""
    return error is not None and (error == TASK_CANCEL_ERROR or error.startswith(TASK_CANCEL_SYSTEM_ERROR))


class MediaFileStatus(StrEnum):
    PENDING = "pending"
    SCRAPED = "scraped"
    FAILED = "failed"
    SKIP = "skip"


class TaskGroupKind(StrEnum):
    """请求分组的来源: 一次用户请求 (或一次定时运行) 派生的全部任务归一组."""

    SCAN = "scan"
    SUBMIT = "submit"
    BATCH_SUBMIT = "batch_submit"
    RESUME = "resume"
    RETRY = "retry"
    READJUDICATE = "readjudicate"
    RETRANSLATE = "retranslate"
    SCHEDULE = "schedule"
    LOOSE = "loose"
    """零散任务: 按本地日期分组 (``params.day``), 隔天新开一组."""
    SYSTEM = "system"
    """系统自动排的任务 (定时检查、补抓、重算标记等): 按本地日期分组 (``params.day``), 不混进手动的零散任务."""
    RECOMPUTE = "recompute"
    """一次离线重算: 一次一组."""
    HISTORY = "history"


class TaskGroupStatus(StrEnum):
    """组内仍有排队 / 运行中的任务为 ACTIVE, 否则 FINISHED. 缓存值, 以组内任务实际状态为准."""

    ACTIVE = "active"
    FINISHED = "finished"


class RoutineType(StrEnum):
    CLEANUP = "cleanup"
    UPSCALE = "upscale"
    R18_IMPORT = "r18_import"
    RESCRAPE = "rescrape"
    SEMANTIC_INDEX = "semantic_index"
    SERIES_REFRESH = "series_refresh"
    POSTER_UPSCALE = "poster_upscale"
    ACTOR_REFRESH = "actor_refresh"  # (fork) 每月更新演员资料


class TaskStatus(StrEnum):
    QUEUED = "queued"
    RUNNING = "running"
    DONE = "done"
    FAILED = "failed"


RETAINED_TASK_TYPES = frozenset({TaskType.SCRAPE, TaskType.ACTOR_SCRAPE})
"""批量清除任务时可能保留的类型: 它们的结果里带各站 ``outcomes`` (抓取时间与结果), 「补全来源库」(``SOURCES_BACKFILL``)
补各站抓取时间要用. 只留来源库启用前、全范围回填还没做过时的记录 (``db/repos/tasks.py::retained_scrapes``). 单条手动 (点名) 删除不受影响."""
RETAINED_TASK_NOTE = "来源库启用前的刮削任务记录暂时保留 (先跑一次「补全来源库」才能清), 批量清除时已跳过"


class TaskErrorKind(StrEnum):  # (fork)
    """任务失败的原因类别 (处理器按原因类型给出, 不看错误文案). 落在失败任务 ``result`` 的 ``_error_kind`` 键, 不需要迁移."""

    TARGET_MISSING = "target_missing"
    """任务要处理的对象 (演员 / 影片 / 媒体库 / 系列清单等) 已不存在: 重试必然再失败."""
    PREVIEW_EXPIRED = "preview_expired"
    """(fork) 任务依赖的清单 / 预览只在内存里, 已过期、重启丢失或执行过: 原样重试必然再失败, 要重新扫描或生成预览."""


RESULT_ERROR_KIND_KEY = "_error_kind"  # (fork)
"""失败任务 ``result`` 里记 ``TaskErrorKind`` 的键. 下划线开头的键是任务页的内部标记, 不属于按类型的结果载荷, 接口输出前剥掉."""
RESULT_RETRIED_BY_KEY = "_retried_by"  # (fork)
"""失败任务 ``result`` 里记「已由哪个新任务重试」的键 (新任务的 id). 带它的失败任务不计入请求组的失败数."""


class FeedItemState(StrEnum):
    ACTIVE = "active"
    IGNORED = "ignored"
    ALL = "all"


class FeedItemReadState(StrEnum):
    UNREAD = "unread"
    READ = "read"
    ALL = "all"


# 列表排序字段显式枚举, 禁止 getattr 反射任意列名; 未映射的枚举值须在 repository 报错.


class SortOrder(StrEnum):
    ASC = "asc"
    DESC = "desc"


class MetadataSortField(StrEnum):
    NUMBER = "number"
    TITLE = "title"
    STUDIO = "studio"
    RELEASE = "release"
    CREATED_AT = "created_at"
    UPDATED_AT = "updated_at"
    FILE_COUNT = "file_count"
    SCORE = "score"
    RANDOM = "random"


class MediaSortField(StrEnum):
    NUMBER = "number"
    PATH = "path"
    STATUS = "status"
    SIZE = "size"
    CREATED_AT = "created_at"
    UPDATED_AT = "updated_at"


class TaskSortField(StrEnum):
    TYPE = "type"
    STATUS = "status"
    PRIORITY = "priority"
    CREATED_AT = "created_at"
    STARTED_AT = "started_at"
    FINISHED_AT = "finished_at"


class FacetSortField(StrEnum):
    NAME = "name"
    COUNT = "count"


class ActorSortField(StrEnum):
    NAME = "name"
    COUNT = "count"
    UPDATED_AT = "updated_at"
    HAS_IMAGE = "has_image"
    BIRTHDAY = "birthday"
    HEIGHT = "height"
    BUST = "bust"
    WAIST = "waist"
    HIP = "hip"
    CUP = "cup"


class FacetKind(StrEnum):
    ACTOR = "actor"
    DIRECTOR = "director"
    TAG = "tag"
    STUDIO = "studio"
    PUBLISHER = "publisher"
    SERIES = "series"
    USER_TAG = "user_tag"


class FacetRuleAction(StrEnum):
    ALIAS = "alias"
    BLOCK = "block"


class FacetRuleOrigin(StrEnum):
    """分类规则的来路: 人在界面或接口建的是 MANUAL; 「同步片商 / 厂牌名」按 r18dev 牌子算出的是 R18DEV (可整批重算)."""

    MANUAL = "manual"
    R18DEV = "r18dev"


# 可写 FacetRule 的 kind (与刮削投影对应; user_tag 硬删, 不进规则表).
SCRAPE_FACET_KINDS: frozenset[FacetKind] = frozenset(
    {
        FacetKind.ACTOR,
        FacetKind.DIRECTOR,
        FacetKind.TAG,
        FacetKind.STUDIO,
        FacetKind.PUBLISHER,
        FacetKind.SERIES,
    }
)


class _HasSubtitleProperty(property):
    """``MediaFile.has_subtitle`` 的实现, 只允许实例访问.

    类属性访问得到的是描述符本身, 与布尔值比较恒不相等: 该名字写进 SQL 表达式
    (例如 ``MediaFile.has_subtitle == True``) 不报错, 会静默编译出 ``WHERE false`` 并返回空集.
    因此比较与真值判断直接报错, 该误用无法静默通过; SQL 判定中字一律用 ``has_subtitle_predicate()``.
    """

    __hash__ = property.__hash__

    def _reject(self) -> NoReturn:
        raise TypeError("MediaFile.has_subtitle 只可用于实例; SQL 判定请用 has_subtitle_predicate()")

    def __eq__(self, other: object) -> bool:
        self._reject()

    def __ne__(self, other: object) -> bool:
        self._reject()

    def __bool__(self) -> bool:
        self._reject()


class MediaFile(SQLModel, table=True):
    __tablename__ = "media_files"  # type: ignore[assignment]
    __table_args__ = (Index("ix_media_files_metadata_id", "metadata_id", sqlite_where=text("metadata_id IS NOT NULL")),)

    id: int | None = Field(default=None, primary_key=True)
    # 库内身份为 NFC. 写入与按路径查找只经 Repository (`nfc_path`).
    path: str = Field(unique=True, nullable=False, index=True)
    #: path 的归一化比较键 (NFC / normcase / normpath), 随 path 写入; 只供 watcher 前缀查询.
    path_key: str = Field(index=True)
    oshash: str | None = None
    size: int | None = None
    duration: float | None = None
    codec: str | None = None
    number: str | None = Field(default=None, index=True)
    status: MediaFileStatus = Field(default=MediaFileStatus.PENDING, index=True)
    # 文件相位: path 的投影, 随 path 写入/更新; 不进对外 PATCH.
    mosaic: Mosaic | None = Field(default=None, index=True)
    #: 第一层事实: 同目录存在库 `subtitle_extensions` 命中的关联字幕文件 (不看语言). 登记 / 换 path / 库扫描时重新检查.
    has_external_subtitle: bool = Field(default=False, index=True)
    #: 第二层判定: 关联字幕正文判为中文 (`parsing/subtitle_language.py`); NULL 为还没判定, 生效值退回
    #: `has_external_subtitle`. 判定依据与结论在 `subtitle_judgement`.
    chinese_subtitle: bool | None = Field(default=None, index=True)
    subtitle_judgement: dict[str, Any] | None = Field(default=None, sa_column=Column(JSON, nullable=True))
    #: (fork, Q556) 中字生效值变了、NFO 与图片上的文件标记还没校正成 (任务失败 / 没跑成): 库扫描据此补排.
    file_marks_pending: bool = Field(default=False, sa_column_kwargs={"server_default": false()})
    #: 实测的视频画面宽高 (像素), 读不出为空. 登记时读取, 库扫描只对空值补读.
    video_width: int | None = None
    video_height: int | None = None
    #: 实测帧率 (容器原值, 如 23.976); 标称整数值与显示见 `parsing/file_info.py::nominal_frame_rate`.
    video_frame_rate: float | None = None
    #: 用户手动设定的立体排布; 空为未设定, ``NONE`` 为明确设为非立体. 自动猜测不落库, 见
    #: `parsing/file_info.py::effective_stereo_format`.
    stereo_format: StereoFormat | None = None
    #: 有效分辨率: 有实测宽高取其分档, 否则取文件名标记; 口径见 `parsing/file_info.py::effective_definition`.
    definition: str | None = Field(default=None, index=True)
    metadata_id: int | None = Field(default=None, foreign_key="metadata.id")
    library_id: int = Field(foreign_key="libraries.id", index=True)
    created_at: datetime = Field(default_factory=_utcnow)
    updated_at: datetime = Field(default_factory=_utcnow)

    @_HasSubtitleProperty
    def has_subtitle(self) -> bool:
        """中字的生效值: 已判定取 ``chinese_subtitle``, 没判定过取 ``has_external_subtitle``. 文件名标记不算."""
        return self.chinese_subtitle if self.chinese_subtitle is not None else self.has_external_subtitle


def has_subtitle_predicate() -> ColumnElement[bool]:
    """`MediaFile.has_subtitle` 的 SQL 等价式: ``coalesce(chinese_subtitle, has_external_subtitle)``.

    判定中字的查询与筛选一律走这里, 与实例属性口径必须一致.
    """
    return func.coalesce(col(MediaFile.chinese_subtitle), col(MediaFile.has_external_subtitle)).is_(True)


class _VrProperty(property):
    """``Metadata.vr`` 的实现, 只允许实例访问.

    类属性访问得到的是描述符本身, 与布尔值比较恒不相等: 该名字写进 SQL 表达式
    (例如 ``Metadata.vr == True``) 不报错, 会静默编译出 ``WHERE false`` 并返回空集.
    因此比较与真值判断直接报错, 该误用无法静默通过; SQL 判定一律用 ``metadata_vr_predicate()``.
    """

    __hash__ = property.__hash__

    def _reject(self) -> NoReturn:
        raise TypeError("Metadata.vr 只可用于实例; SQL 判定请用 metadata_vr_predicate()")

    def __eq__(self, other: object) -> bool:
        self._reject()

    def __ne__(self, other: object) -> bool:
        self._reject()

    def __bool__(self) -> bool:
        self._reject()


class Metadata(SQLModel, table=True):
    __tablename__ = "metadata"  # type: ignore[assignment]
    __table_args__ = (
        # (number, variant) 唯一, number 大小写不敏感 (COLLATE NOCASE); 存库保留首次写入的原始大小写.
        # 只按 number 查询仍能用这个索引的前缀.
        Index("ix_metadata_number", text("number COLLATE NOCASE"), "variant", unique=True),
        # 列表默认排序 ORDER BY updated_at DESC, id ASC; 方向写进索引定义才不必临时排序:
        # 反向扫描升序索引得到的是 updated_at DESC, id DESC, 兜底列方向相反.
        Index("ix_metadata_updated_at_id", text("updated_at DESC"), "id"),
        # 列表可选排序键同为 ORDER BY x DESC, id ASC: 单列方向索引 + rowid 兜底, 同 ix_metadata_updated_at_id.
        Index("ix_metadata_created_at", text("created_at DESC")),
        Index("ix_metadata_title", text("title DESC")),
        Index("ix_metadata_release", text("release DESC")),
    )

    id: int | None = Field(default=None, primary_key=True)
    number: str = Field(nullable=False)
    #: 同号不同片的区分值, 只在内部使用: 空串是主条目 (现有全部条目), 拆出的条目填年份 (如 "2009") 或序号 ("2");
    #: 不进对外 PATCH, 不写入 NFO 与文件名. 同号的多个条目称兄弟条目 (契约见 docs/dev/data-model.md).
    variant: str = Field(default="", sa_column=Column(String, nullable=False, server_default=text("''")))
    #: 番号类型; 只在条目创建时落定 (契约见 docs/dev/data-model.md), 不随挂载文件或后续刮削变化, 也不进对外 PATCH.
    content_type: ContentType = Field(default=ContentType.WESTERN, index=True)

    title: str | None = None
    actors: list[str] = Field(default_factory=list, sa_column=Column(JSON))
    # studio/publisher/series 同时投影到目录表.
    studio: str | None = Field(default=None, index=True)
    publisher: str | None = Field(default=None, index=True)
    release: str | None = None
    # 实体版发售日与配信开始日, 来源事实, 只读展示, 不随 ``release`` 锁定; ``release`` 为实体优先的取值.
    release_physical: str | None = None
    release_digital: str | None = None
    runtime: int | None = None
    tags: list[str] = Field(default_factory=list, sa_column=Column(JSON))
    series: str | None = Field(default=None, index=True)
    # 长文本存纯文本, 上游 HTML/实体在入库前经 utils.text 归一, 见 docs/dev/data-model.md.
    plot: str | None = None
    directors: list[str] = Field(default_factory=list, sa_column=Column(JSON))

    poster_urls: list[str] = Field(default_factory=list, sa_column=Column(JSON))
    thumb_urls: list[str] = Field(default_factory=list, sa_column=Column(JSON))
    trailer_urls: list[str] = Field(default_factory=list, sa_column=Column(JSON))

    # 按站点分组, 禁止扁平合并.
    extrafanart_urls: dict[str, list[str]] = Field(default_factory=dict, sa_column=Column(JSON))
    # 每站独立, 禁止折成单值.
    scores: dict[str, float] = Field(default_factory=dict, sa_column=Column(JSON))
    # 综合评分: 由 scores / raw / locked_fields 与 rating 配置派生, 只经 ``aggregate.rating`` 计算; 契约见 docs/dev/data-model.md.
    rating: float | None = None
    # 个人评分 (0-10): 只由用户写入, 刮削、聚合与综合评分派生都不触及, 不纳入字段锁; 契约见 docs/dev/data-model.md.
    user_rating: float | None = None
    external_ids: dict[str, str] = Field(default_factory=dict, sa_column=Column(JSON))
    source_urls: dict[str, str] = Field(default_factory=dict, sa_column=Column(JSON))
    field_sources: dict[str, str] = Field(default_factory=dict, sa_column=Column(JSON))
    # 各站原始快照, 供离线重新聚合.
    raw: dict[str, dict[str, Any]] = Field(default_factory=dict, sa_column=Column(JSON))
    #: 第二层 (``lineage.db``) 里当前生效的身份判定 id: 这部片现在的库值是在哪次判定之下取的. 第二层写失败时不更新,
    #: 自检据此把这部片列为「库值无来源记录」; 契约见 docs/dev/lineage.md.
    lineage_judgment_id: int | None = Field(default=None)
    # 字段级锁定; 契约见 docs/dev/data-model.md.
    locked_fields: list[str] = Field(
        default_factory=list, sa_column=Column(JSON, nullable=False, server_default=text("'[]'"))
    )
    #: ``locked_fields`` 里哪些锁是用户加的 (界面设锁、手改写入随之加锁、选来源时保持锁定); 其余没有用户证据的锁重导时解开.
    #: 只在锁存在时有意义; 锁被解开时一并去掉. 契约见 docs/dev/data-model.md.
    user_locked_fields: list[str] = Field(
        default_factory=list, sa_column=Column(JSON, nullable=False, server_default=text("'[]'"))
    )

    #: 弃置时刻; 非空即「弃置」状态 (视频已打成 rar 移出媒体库), 列单独存是为了筛选. 只经弃置 / 撤销任务写入,
    #: 不进对外 PATCH, 重新刮削也不碰它.
    discarded_at: datetime | None = Field(default=None, index=True)
    #: 弃置的原因、评价与压缩包位置, 形状见 ``db/discard.py::DiscardRecord``; 与 ``discarded_at`` 同生同灭.
    discard: dict | None = Field(default=None, sa_column=Column(JSON))

    created_at: datetime = Field(default_factory=_utcnow)
    updated_at: datetime = Field(default_factory=_utcnow)

    @property
    def poster_url(self) -> str | None:
        return self.poster_urls[0] if self.poster_urls else None

    @property
    def thumb_url(self) -> str | None:
        return self.thumb_urls[0] if self.thumb_urls else None

    @property
    def trailer_url(self) -> str | None:
        return self.trailer_urls[0] if self.trailer_urls else None

    @property
    def extrafanart(self) -> list[str]:
        """最高优先级站点的剧照, 与 poster_url / thumb_url 取首项一致."""
        if not self.extrafanart_urls:
            return []
        return list(next(iter(self.extrafanart_urls.values())))

    @property
    def score(self) -> float | None:
        """生效分: 个人评分优先, 其次综合评分, 尚未派生 (None) 时回退 ``scores`` 首值."""
        if self.user_rating is not None:
            return self.user_rating
        if self.rating is not None:
            return self.rating
        if not self.scores:
            return None
        return float(next(iter(self.scores.values())))

    @_VrProperty
    def vr(self) -> bool:
        """判定口径与词表见 `parsing.is_vr`; 不物化列.

        ``MediaFile.definition`` 依赖它: 合并条目与解绑时由仓库重算; 标签手动编辑、分类规则改名合并与重新刮削改了标签都不重算, 整理与更新文件标记按当前值现算兜底.
        """
        return is_vr(self.tags or [])


def metadata_not_discarded(film: Any = Metadata) -> ColumnElement[bool]:
    """(fork) 影片没被弃置. 片库列表、分类页与演员 / 系列的计数、统计默认只算这一类, 弃置片的数据单独成一类 (规则: 弃置片的数据分离);
    各处统一用这个条件, 不各写各的 ``discarded_at IS NULL``. ``film``: 查别名 (``aliased(Metadata)``) 时传进来."""
    return col(film.discarded_at).is_(None)


def metadata_vr_predicate() -> ColumnElement[bool]:
    """`Metadata.vr` 的 SQL 等价式: 标签整体命中 `parsing.VR_TAGS` (忽略大小写与首尾空白).

    谓词在查询时现算而不走物化列: ``tags`` 是真值列, 修改它的路径不止一处, 逐处重算必漏.
    """
    tags = func.json_each(col(Metadata.tags)).table_valued("value")
    return exists(select(1).select_from(tags).where(func.lower(func.trim(tags.c.value)).in_(VR_TAGS)))


def metadata_number_predicate(number: str) -> ColumnElement[bool]:
    """番号相等判定, 大小写不敏感.

    比较必须带 ``COLLATE NOCASE`` 才能命中 ``ix_metadata_number``; 等价式 ``lower(number) = lower(?)``
    无法命中该索引, 计划退化为覆盖索引扫描, 成本随表行数增长.
    """
    return col(Metadata.number).collate("NOCASE") == number


def metadata_number_matches(number: Mapped[str]) -> ColumnElement[bool]:
    """``metadata_number_predicate`` 的连接形态: 外表的番号列与 ``Metadata.number`` 大小写不敏感相等, 同样命中 ``ix_metadata_number``."""
    return col(Metadata.number).collate("NOCASE") == number


class TaskGroup(SQLModel, table=True):
    """一次请求一行: 任务页的列表单位. 归属只认 ``Task.group_id``, 不按任务号推断 (任务号会被复用)."""

    __tablename__ = "task_groups"  # type: ignore[assignment]
    # 清空后的组行会被删除: 禁止复用 id, 否则被删组的残留引用 (审核行里记的组号) 会指到别的请求.
    __table_args__ = {"sqlite_autoincrement": True}

    id: int | None = Field(default=None, primary_key=True)
    kind: TaskGroupKind = Field(index=True)
    title: str = Field(default="")
    """展示用的对象名 (库名 / 计划名 / 数量等); 来源的文案由前端按 kind 本地化."""
    params: dict = Field(default_factory=dict, sa_column=Column(JSON, nullable=False))
    """发起参数摘要 (只放排查用的标量, 不放完整载荷)."""
    status: TaskGroupStatus = Field(default=TaskGroupStatus.ACTIVE, index=True)
    created_at: datetime = Field(default_factory=_utcnow, index=True)
    archived_at: datetime | None = Field(default=None)  # (fork)
    """已清除 (归档) 的时间: 清除后组里只剩有意保留的任务 (刮削类记录 / 翻译失败) 时标记, 任务与组行都不删.
    默认列表不显示已归档的组, 除非组里又有排队 / 运行中的任务, 或归档后新增了任务."""


class Task(SQLModel, table=True):
    __tablename__ = "tasks"  # type: ignore[assignment]
    __table_args__ = (
        Index("ix_tasks_group_status_finished", "group_id", "status", "finished_at"),
        # (fork) 任务列表默认按它倒序取一页; 没有它时每次把整张表连同结果列读一遍再排序
        Index("ix_tasks_created_at", text("created_at DESC")),
        # (fork) 按番号查「已成功刮过的任务」(``list_site_ok_numbers``); 查询里的表达式与条件须与这里一致
        Index(
            "ix_tasks_scrape_done_number",
            text("upper(json_extract(payload, '$.number'))"),
            "finished_at",
            sqlite_where=text("type = 'SCRAPE' AND status = 'DONE'"),
        ),
    )

    id: int | None = Field(default=None, primary_key=True)
    type: TaskType = Field(index=True)
    status: TaskStatus = Field(default=TaskStatus.QUEUED, index=True)
    payload: dict = Field(default_factory=dict, sa_column=Column(JSON))
    result: dict | None = Field(default=None, sa_column=Column(JSON))
    error: str | None = None
    retries: int = Field(default=0)
    priority: int = Field(default=0)
    # 链根 id: 根任务指向自己, 裸任务为 None. 按此列一次取出整链.
    root_task_id: int | None = Field(default=None, index=True)
    # 所属请求分组 (``task_groups.id``, 不建外键: 与 root_task_id 同样, 免去 SQLite 重建大表).
    # 后继任务继承父任务的组; 迁移前的存量任务归「历史任务」组.
    group_id: int | None = Field(default=None, index=True)
    created_at: datetime = Field(default_factory=_utcnow)
    started_at: datetime | None = None
    finished_at: datetime | None = None
    operator: str | None = None  # (fork) 经接口写入或改动它的操作者, 见 ``db/operator_stamp.py``


class TaskIdCounter(SQLModel, table=True):
    """(fork) 已发出的最大任务号 (单行 ``id=1``), 见 ``db/task_ids.py``."""

    __tablename__ = "task_id_counter"  # type: ignore[assignment]

    id: int | None = Field(default=None, primary_key=True)
    last: int = Field(default=0)


class TaskLink(SQLModel, table=True):
    """后继边的 key 与去重以本表为准. 删除父任务只清理出边, 不删除子任务节点."""

    __tablename__ = "task_links"  # type: ignore[assignment]
    __table_args__ = (UniqueConstraint("parent_task_id", "key", name="uq_task_links_parent_key"),)

    id: int | None = Field(default=None, primary_key=True)
    parent_task_id: int = Field(foreign_key="tasks.id", index=True)
    child_task_id: int = Field(foreign_key="tasks.id", index=True)
    key: str = Field(nullable=False)
    """父内后继语义键; UNIQUE(parent, key) 保证同父同名一条边."""
    created_at: datetime = Field(default_factory=_utcnow)


def default_copy_resources() -> list[DownloadableResource]:
    """新建库的 ``copy_resources`` 默认值: 全部资源, 不含预告片. 库创建的各条路径共用."""
    return [r for r in DownloadableResource if r != DownloadableResource.trailer]


class Library(SQLModel, table=True):
    """每个 MediaFile 必须持久关联到唯一 Library (library_id 非空 FK)."""

    __tablename__ = "libraries"  # type: ignore[assignment]
    __table_args__ = {"sqlite_autoincrement": True}  # (fork, Q623) 删掉的库号不复用: 整理记录按库号关联

    id: int | None = Field(default=None, primary_key=True)
    name: str = Field(nullable=False)
    path: str = Field(nullable=False)
    """主文件夹: 整理在本库时按模板落在这里 (相对模板的根)."""
    extra_paths: list[str] = Field(default_factory=list, sa_column=Column(JSON, nullable=False, server_default="[]"))
    """(fork) 额外的来源文件夹: 与主文件夹一样扫描、监控, 其中的片归本库; 整理时按模板落到去向库或主文件夹."""
    automation: LibraryAutomation = Field(default=LibraryAutomation.SCRAPE)
    """自动化级别: none 不监控 / watch 仅入库 / scrape 入库并自动刮削. 库本身始终有效."""
    auto_organize: bool = Field(default=False)
    """刮削成功后为该文件自动入队 ORGANIZE (单文件范围, 随刮削任务成链).

    与 `automation` 正交: none / watch 下手动刮削同样触发. 只影响新后继, 不撤销已入队的整理.
    """
    ingest: LibraryIngest = Field(default=LibraryIngest.NATIVE)
    """文件发现通道. clouddrive 不 schedule Observer, 由 webhook 按 cloud_path 分流."""
    cloud_path: str | None = None
    """CloudDrive 虚拟路径 (POSIX, 如 /115open/云下载). ingest=clouddrive 时必填."""
    recursive: bool = Field(default=True)
    patterns: list[str] = Field(default_factory=list, sa_column=Column(JSON, nullable=False))
    move_mode: MoveMode = Field(default=MoveMode.MOVE)
    video_template: PathTemplate = Field(default=VIDEO_TEMPLATE_DEFAULT)
    link_template: PathTemplate | None = None
    """空则不创建链接. 非空时 ORGANIZE 在视频就位后按此模板写 strm 或符号链接, 必须在库外."""
    link_mode: LinkMode = Field(default=LinkMode.STRM)
    """link_template 非空时: strm 写 .strm 文本; symlink 做文件系统符号链接."""
    strm_content_template: StrmContentTemplate | None = None
    """仅 link_mode=strm: .strm 正文模板. 空则写视频绝对路径. 占位符与路径模板相同."""
    thumb_template: PathTemplate | None = None
    poster_template: PathTemplate | None = None
    fanart_template: PathTemplate | None = None
    extrafanart_template: PathTemplate | None = None
    extrafanart_name_template: ExtrafanartNameTemplate | None = None
    """剧照文件名模板; 空则 `{index}.jpg`. 只能是文件名, 必须含 `{index}` 或 `{index_padded}`."""
    nfo_template: PathTemplate | None = None
    trailer_template: PathTemplate | None = None
    subtitle_template: PathTemplate | None = None
    subtitle_extensions: SubtitleExtensions = Field(
        default_factory=lambda: list(DEFAULT_SUBTITLE_EXTENSIONS), sa_column=Column(JSON, nullable=False)
    )
    """ORGANIZE 时在视频同目录发现字幕的扩展名列表; 空列表关闭."""
    write_nfo: bool = Field(default=True)
    copy_resources: list[DownloadableResource] = Field(
        default_factory=default_copy_resources,
        sa_column=Column(JSON, nullable=False),
    )
    trailer_pattern: TrailerPattern = Field(default=DEFAULT_TRAILER_PATTERN, sa_column=Column(String, nullable=False))
    """匹配文件名 (含扩展名) 的正则; 命中则扫描/监控跳过. 空串关闭."""
    blacklist_patterns: list[BlacklistPattern] = Field(default_factory=list, sa_column=Column(JSON, nullable=False))
    """文件名正则列表, 命中任一则扫描/监控跳过, 并作为无效文件进入清理清单. 空列表关闭."""
    min_file_size: MinFileSize = Field(default=0)
    """最小视频大小 (字节). 小于此值的扫描视频在 REFRESH/监控跳过, 并作为无效文件进入清理清单. 0 关闭.

    只对扫描视频扩展名生效 (与 watcher.media_extensions / MEDIA_EXTENSIONS 同一套);
    图片、NFO、字幕、`.strm` 指针都不参与.
    """
    series_kind: LibrarySeriesKind = Field(default=LibrarySeriesKind.NONE)
    """库对系列的口径: 单集库 / 系列库下, 放错库的影片整理到 ``misfit_target_id``. none 不检查."""
    organize_target_id: int | None = None
    """非空时本库不需纠错的影片整理到该库 (libraries.id; 无外键, 删库时由应用层置空)."""
    misfit_target_id: int | None = None
    """放错库的影片整理到该库 (libraries.id; 无外键, 删库时由应用层置空)."""

    @property
    def roots(self) -> list[str]:
        """(fork) 本库全部文件夹: 主文件夹在前, 额外文件夹按填写顺序."""
        return [self.path, *self.extra_paths]

    def root_of(self, path: str | Path) -> str | None:
        """(fork) ``path`` 所在的本库文件夹 (各文件夹互不嵌套; 万一嵌套取最深的); 不在任何文件夹下为 None."""
        hits = [root for root in self.roots if path_is_under(path, root)]
        return max(hits, key=len) if hits else None

    def root_for(self, path: str | Path) -> str:
        """(fork) 同 ``root_of``, 不在任何文件夹下时退回主文件夹 (旧口径)."""
        return self.root_of(path) or self.path

    def contains(self, path: str | Path) -> bool:
        """(fork) ``path`` 在本库任一文件夹下."""
        return self.root_of(path) is not None


class Schedule(SQLModel, table=True):
    __tablename__ = "schedules"  # type: ignore[assignment]

    id: int | None = Field(default=None, primary_key=True)
    name: str | None = None
    cron: str = Field(nullable=False)
    cron_local: bool = Field(default=False, sa_column_kwargs={"server_default": text("0")})
    """cron 的时区口径: 真按本机时间 (含夏令时) 解释, 假按 UTC. 迁移前的行为假, 新建行为真; 持久化格式契约."""
    task_type: RoutineType = Field()
    payload: dict = Field(default_factory=dict, sa_column=Column(JSON))
    enabled: bool = Field(default=True)
    last_run: datetime | None = None
    next_run: datetime | None = None


class Feed(SQLModel, table=True):
    """远程发现源. 间隔与刮削属性按源绑定, 不写入 HotSettings."""

    __tablename__ = "feeds"  # type: ignore[assignment]

    id: int | None = Field(default=None, primary_key=True)
    name: str = Field(nullable=False)
    url: str = Field(unique=True, nullable=False, index=True)
    group: str = Field(default="", nullable=False)
    """斜杠伪路径 (如 jav/rsshub). 空串为未分组; 前端据此建树, 库内不存目录实体."""
    enabled: bool = Field(default=True)
    """是否纳入定期拉取. 关闭后仍可立即拉取."""
    auto_enqueue: bool = Field(default=True)
    """发现新番号时是否入队 SCRAPE. 关闭后仍写 FeedItem, 刮削改由历史表手动选."""
    interval_seconds: int = Field(default=3600)
    """拉取间隔 (秒). 范围由 API 校验 60–86400; 表单默认按小时."""
    number_pattern: str | None = None
    """可选正则; 设置后只使用该正则, 不回退 extract_number."""
    content_type: ContentType | None = None
    """显式内容类型; None 则 infer_content_type."""
    use_cache: list[str] = Field(default_factory=lambda: ["metadata", "trans"], sa_column=Column(JSON, nullable=False))
    ignore_keywords: list[str] = Field(default_factory=list, sa_column=Column(JSON, nullable=False))
    """字面量关键词; 标题或番号命中则写入 ignored_at, 不入队 SCRAPE."""
    etag: str | None = None
    last_modified: str | None = None
    next_fetch_at: datetime | None = None
    last_fetched_at: datetime | None = None
    last_error: str | None = None
    last_enqueued: int = Field(default=0)


class FeedItem(SQLModel, table=True):
    """某源曾见过的 RSS/Atom 条目. (feed_id, item_key) 是去重真值."""

    __tablename__ = "feed_items"  # type: ignore[assignment]
    # 列表 ORDER BY coalesce(published_at, created_at), id; 表达式必须与查询一致才能命中该索引.
    __table_args__ = (
        UniqueConstraint("feed_id", "item_key", name="uq_feed_items_feed_id_item_key"),
        Index("ix_feed_items_list_order", text("coalesce(published_at, created_at)"), "id"),
        # 默认视图同时带 ignored_at IS NULL, 过滤列进前缀才能一并满足筛选与排序;
        # state=all 不带该过滤, 仍走 ix_feed_items_list_order.
        Index("ix_feed_items_state_list_order", "ignored_at", text("coalesce(published_at, created_at)"), "id"),
        # 未读计数: 两个 NULL 谓词后按 feed_id 聚合, 三列都进索引才能覆盖.
        Index("ix_feed_items_unread", "ignored_at", "read_at", "feed_id"),
    )

    id: int | None = Field(default=None, primary_key=True)
    feed_id: int = Field(foreign_key="feeds.id", index=True)
    item_key: str = Field(nullable=False)
    title: str | None = None
    link: str | None = None
    description: str | None = Field(default=None, sa_column=Column(Text, nullable=True))
    """条目正文 (RSS description / Atom content), 供阅读器渲染. 首次写入后不随源更新."""
    number: str | None = None
    ignored_at: datetime | None = Field(default=None, index=True)
    read_at: datetime | None = Field(default=None, index=True)
    """用户已读时间. 与 ignored_at 正交, 不改变去重, 不随源更新."""
    published_at: datetime | None = None
    """源给出的发布时间 (RSS pubDate / Atom published, 否则 updated). 列表按此新→旧; 空则回退 created_at."""
    created_at: datetime = Field(default_factory=_utcnow)


class Resource(SQLModel, table=True):
    """一等存储 (非 LRU). url 为 locator: 外部图用真实 URL; 裁剪派生用
    ``derived:{sha256(src_url)}:crop:{args}`` (args 为右侧比或 ``box:L,T,R,B``).
    """

    __tablename__ = "resources"  # type: ignore[assignment]

    id: int | None = Field(default=None, primary_key=True)
    url: str = Field(unique=True, nullable=False, index=True)
    file_path: str = Field(nullable=False, index=True)
    """相对 resources 目录的两级散列路径; 按 hash 前缀定位时依赖其索引."""
    content_hash: str | None = None
    """文件 SHA-256; 就地超分后必须更新."""
    size: int | None = None
    mime_type: str | None = None
    """入库与就地超分后按内容判定; ``NULL`` 与 ``application/octet-stream`` 表示类型未定."""
    meta: dict[str, Any] = Field(default_factory=dict, sa_column=Column(JSON))
    """派生/处理追溯. 裁剪: {'op':'crop','src':源url,'args':str};
    任意资源被超分后追加 {'sr': {tool,model,scale}}. 判裁切按 ``scale`` 从盘上尺寸除回. 原始未处理图为 {}."""
    downloaded_at: datetime = Field(default_factory=_utcnow)


# --- 分类索引 (爬取侧投影) ---
#
# Metadata 上 JSON/标量列仍是刮削与 NFO 真值; 下列实体 + 关联表是查询投影.
# Actor 为一等人物实体 (孤儿保留, 仅 ``POST /maintenance/orphans`` 清理无资料且用户没动过的): name 为展示名, 别名行在 ActorAlias; 跨名屏蔽见 FacetRule(block).


class Actor(SQLModel, table=True):
    """人物元数据宿主; 无影片关联时保留 (孤儿清理只删无资料、用户没动过的). name 为展示名 (全局唯一); 别名见 ActorAlias."""

    __tablename__ = "actors"  # type: ignore[assignment]

    id: int | None = Field(default=None, primary_key=True)
    name: str = Field(unique=True, nullable=False, index=True)
    #: ``utils/name_key.py::match_key(name)``, 由 ORM 写入事件维护; 只用于判断「是不是同一个」, 不唯一.
    match_key: str = Field(default="", index=True, sa_column_kwargs={"server_default": ""})

    gender: ActorGender = Field(default=ActorGender.UNKNOWN, index=True)
    birthday: str | None = None
    birthplace: str | None = None
    height: int | None = None
    bust: int | None = None
    waist: int | None = None
    hip: int | None = None
    cup: str | None = None
    overview: str | None = None
    overview_hash: str | None = Field(default=None, index=True)
    """``overview`` 原文的哈希 (``utils/text.py::overview_source_hash``), 由 ORM 写入事件维护; 译文表按它 join 筛选."""
    tagline: str | None = None
    image_urls: list[str] = Field(default_factory=list, sa_column=Column(JSON))
    provider_ids: dict[str, str] = Field(default_factory=dict, sa_column=Column(JSON))
    source_urls: dict[str, str] = Field(default_factory=dict, sa_column=Column(JSON))
    field_sources: dict[str, str] = Field(default_factory=dict, sa_column=Column(JSON))
    raw: dict[str, dict[str, Any]] = Field(default_factory=dict, sa_column=Column(JSON))
    # 人物字段级锁定; 契约见 docs/dev/data-model.md.
    locked_fields: list[str] = Field(
        default_factory=list, sa_column=Column(JSON, nullable=False, server_default=text("'[]'"))
    )

    last_scraped_at: datetime | None = None
    """最近一次演员刮削结束的时间 (成功或失败都写, 任务记录被清掉也不丢); 空 = 从没刮削过. 落盘前确认的「演员资料未刮削」据此判断."""

    data_exhausted_at: datetime | None = None
    """各站已查、来源没有资料: 该查的站都查过 (没有失败、没有退回旧快照), 有站点身份核对通过, 头像、生日、简介却都还是空 (单片演员、新人)
    时记下判定的时间; 之后不再判定为空则清掉. 30 天 (``actor_scraping.cache_max_age_days``) 内不为「缺资料」重抓, 满了照常重查."""

    created_at: datetime = Field(default_factory=_utcnow)
    updated_at: datetime = Field(default_factory=_utcnow)


class OverviewTranslationStatus(StrEnum):
    OK = "ok"
    """译文已生成 (含中文简繁转换); 显示值取译文."""
    FAILED = "failed"
    """需要翻译但没拿到可用译文 (已自动重试一次); 显示值仍是原文, 待重新翻译."""
    SKIPPED = "skipped"
    """无需翻译 (来源已是目标语言, 或判不出来源语言); 显示值就是原文."""


class ActorOverviewFilter(StrEnum):
    """演员列表按简介翻译状态筛选: 记录里的三种状态, 外加「有简介、没锁、还没有对应当前原文的记录」."""

    OK = "ok"
    FAILED = "failed"
    SKIPPED = "skipped"
    PENDING = "pending"


class ActorOverviewTranslation(SQLModel, table=True):
    """演员简介译文 (第二层数据), 主键 ``(actor_id, source_hash)``.

    第一层 (站点原文, 或用户手写并加锁的文字) 只存在 ``Actor.overview``, 来源站 / 网址 / 抓取时间在
    ``Actor.raw`` 的站点快照里, 翻译从不改写它们. 本表按原文的哈希存译文与复现信息 (模型、提示词摘要、时间、状态):
    原文变了哈希就变, 旧译文自然对不上, 不会被当成当前原文的译文. 显示值由 ``db/actor_overview.py::display_overview``
    计算. 简介对应的行被改动 / 合并后无需搬迁或回写, 按哈希重新匹配即可.
    """

    __tablename__ = "actor_overview_translations"  # type: ignore[assignment]

    actor_id: int = Field(foreign_key="actors.id", ondelete="CASCADE", primary_key=True)
    source_hash: str = Field(primary_key=True)
    """``db/actor_overview.py::source_hash(原文)`` (规整空白后的 SHA-256)."""
    status: OverviewTranslationStatus = Field(nullable=False, index=True)
    source_lang: str | None = None
    """翻译时判定的来源语言 (``ja`` / ``en`` / ``zh``), 判不出为空; 手动指定来源语言时也记在这里."""
    translated_text: str | None = Field(default=None, sa_column=Column(Text))
    target_lang: Language | None = None
    model: str | None = None
    """翻译时实际在用的模型; 简繁转换为空."""
    prompt_digest: str | None = None
    """翻译时系统提示词的摘要 (SHA-256 前 12 位); 简繁转换为 ``zhconv``."""
    error_kind: str | None = None
    """``failed`` 时的原因 (``TranslationFailureKind``: unreachable / timeout / http_error / model_not_found / invalid_output / names_altered / other)."""
    error_status_code: int | None = None
    error_retry: str | None = None
    """失败前重问所用的策略 (``llm/translator.py``); (fork) 不合格的失败记 ``LATEST_STRATEGY``, 出了新问法才自动再试; 没重问过为空."""
    attempts: int = Field(default=0, nullable=False, sa_column_kwargs={"server_default": "0"})
    """对这段原文累计的翻译次数 (任务内部的自动重试不计)."""
    translated_at: datetime | None = None
    """最近一次翻译尝试的时间 (成功或失败, UTC)."""
    created_at: datetime = Field(default_factory=_utcnow)
    updated_at: datetime = Field(default_factory=_utcnow)


class ActorTaglineTranslation(SQLModel, table=True):
    """(fork) 演员一句话介绍的译文 (第二层数据), 主键是原文哈希: 全库只有几百种写法, 同一写法只译一次. 原文 (``Actor.tagline``) 不改."""

    __tablename__ = "actor_tagline_translations"  # type: ignore[assignment]

    source_hash: str = Field(primary_key=True)
    """``db/actor_overview.py::source_hash(原文)``."""
    source_text: str = Field(sa_column=Column(Text, nullable=False))
    status: OverviewTranslationStatus = Field(nullable=False)
    translated_text: str | None = Field(default=None, sa_column=Column(Text))
    target_lang: Language | None = None
    model: str | None = None
    error_kind: str | None = None
    """``failed`` 时的原因; ``ok`` 时可为 ``quality:…`` (译后检查的毛病, 见 ``llm/translation_check.py``)."""
    attempts: int = Field(default=0, nullable=False, sa_column_kwargs={"server_default": "0"})
    updated_at: datetime = Field(default_factory=_utcnow)


class ActorPushMark(SQLModel, table=True):
    """上次推送到媒体服务器的简介文本摘要; 摘要变了 (如译文生效) 推送才覆盖服务器上的简介, 不必 force."""

    __tablename__ = "actor_push_marks"  # type: ignore[assignment]

    actor_id: int = Field(foreign_key="actors.id", ondelete="CASCADE", primary_key=True)
    overview_digest: str = Field(nullable=False)
    """确认在服务器上的文本; 还没确认过任何一次为空串."""
    pending_digest: str | None = None
    """准备推、还没收到成功应答的文本 (写请求发出前记下)."""
    pushed_at: datetime = Field(default_factory=_utcnow)


class ActorAlias(SQLModel, table=True):
    """ID→名称一对多. ``(actor_id, name)`` 唯一; ``name`` 列不设全局唯一.
    不存展示名; 切换展示名须同时交换行 (旧展示名入表, 新展示名出表).
    """

    __tablename__ = "actor_aliases"  # type: ignore[assignment]
    __table_args__ = (UniqueConstraint("actor_id", "name", name="uq_actor_aliases_actor_name"),)

    id: int | None = Field(default=None, primary_key=True)
    actor_id: int = Field(foreign_key="actors.id", ondelete="CASCADE", nullable=False, index=True)
    name: str = Field(nullable=False, index=True)
    #: ``utils/name_key.py::match_key(name)``, 由 ORM 写入事件维护; 只用于判断「是不是同一个」, 不唯一.
    match_key: str = Field(default="", index=True, sa_column_kwargs={"server_default": ""})
    position: int = Field(default=0)
    created_at: datetime = Field(default_factory=_utcnow)
    updated_at: datetime = Field(default_factory=_utcnow)


class ActorFieldReviewStatus(StrEnum):
    PENDING = "pending"
    RESOLVED = "resolved"


class ActorFieldReviewKind(StrEnum):
    CONFLICT = "conflict"
    """独立来源各执一词且没有作品佐证, 刮削保留库内原值."""
    SUSPECT = "suspect"
    """某个站点结果无作品佐证、与别的独立来源冲突、页面名字孤立, 刮削整条没用."""
    UNVERIFIED = "unverified"
    """某个站点结果没有作品证据, 页面主名也没有佐证 (不是展示名、不是可信别名、别的独立来源的锚定页没列), 未采用, 待人工核实 (Q181)."""


class ActorFieldReview(SQLModel, table=True):
    """演员刮削合并时多来源取值无法定论 (或有站点结果被判疑似错人) 的待审记录; 同一演员同一字段只有一行, 每次刮削整组替换待审行.

    ``field`` 是 ``ActorField`` 的取值 (冲突) 或 ``source:<站点>`` (疑似错人); 审核入口尚未接入, 行只记事实.
    """

    __tablename__ = "actor_field_reviews"  # type: ignore[assignment]
    __table_args__ = (UniqueConstraint("actor_id", "field", name="uq_actor_field_reviews_actor_field"),)

    id: int | None = Field(default=None, primary_key=True)
    actor_id: int = Field(foreign_key="actors.id", index=True, ondelete="CASCADE")
    field: str
    kind: ActorFieldReviewKind
    status: ActorFieldReviewStatus = Field(index=True)
    candidates: dict[str, list[str]] = Field(default_factory=dict, sa_column=Column(JSON, nullable=False))
    """取值 -> 给出它的站点."""
    kept_value: str | int | None = Field(default=None, sa_column=Column(JSON))
    """刮削之后库里留着的值."""
    reason: str = ""
    fingerprint: str = Field(default="", sa_column_kwargs={"server_default": ""})
    """候选取值集合的摘要; 已处理的行在重刮得到同一集合时不重开, 集合变了就重开 (空串: 旧行, 不重开)."""
    resolution: str | None = None
    """人工结论: ``kept`` 保留库里现值."""
    resolved_at: datetime | None = None
    created_at: datetime = Field(default_factory=_utcnow)
    updated_at: datetime = Field(default_factory=_utcnow)
    operator: str | None = None  # (fork) 经接口写入或改动它的操作者, 见 ``db/operator_stamp.py``


class ActorSiteRetry(SQLModel, table=True):
    """演员某个站因请求失败 (age_verification / cloudflare / timeout 等) 被定时重排「只请求这个站」的次数 (``handlers/actor_retry.py``).

    ``(actor_id, site)`` 唯一; 站点快照不再带失败标记 (请求成功) 后由调度器清掉, 之后再失败重新从 0 数."""

    __tablename__ = "actor_site_retries"  # type: ignore[assignment]

    actor_id: int = Field(foreign_key="actors.id", primary_key=True, ondelete="CASCADE")
    site: str = Field(primary_key=True)
    retries: int = 0
    last_retry_at: datetime = Field(default_factory=_utcnow)


class ActorSiteBackfill(SQLModel, table=True):
    """演员资料来源「对存量补抓」的记录 (``handlers/actor_site_backfill.py``): 一个站一行, 站在这里 = 已经对库里存量演员排过一次只请求这个站的补抓
    (或它是本机制之前就有的老站, ``origin=baseline``, 存量早就刮过, 不补). 新增 / 新启用的资料站不在这里才会触发补抓, 之后不再自动重排."""

    __tablename__ = "actor_site_backfills"  # type: ignore[assignment]

    site: str = Field(primary_key=True)
    origin: str = "backfill"
    """``baseline`` (本机制之前就有的站) 或 ``backfill`` (自动 / 手动排过补抓)."""
    actors: int = 0
    """排了补抓的演员数."""
    queued_at: datetime = Field(default_factory=_utcnow)


class ActorIdentityRecord(SQLModel, table=True):
    """第二层数据: 演员刮削时对每个站点结果做身份核对的判定与依据 (原始结果仍在 ``Actor.raw``, 不因判定改动).

    ``(actor_id, site)`` 唯一, 每次刮削按当时的 ``raw`` 与库里影片重算并整组替换; 这次没核对 (没取到、不再配置)、
    快照仍在 ``raw`` 里的站沿用上次的判定, 不重算. 判定可复现、可调整规则后重算 (核查脚本对 raw 里每份快照都重判).
    """

    __tablename__ = "actor_identity_records"  # type: ignore[assignment]
    __table_args__ = (UniqueConstraint("actor_id", "site", name="uq_actor_identity_records_actor_site"),)

    id: int | None = Field(default=None, primary_key=True)
    actor_id: int = Field(foreign_key="actors.id", index=True, ondelete="CASCADE")
    site: str
    evidence: str
    """作品证据: ``confirmed`` / ``none`` / ``foreign``."""
    status: str
    """合并处置: ``accepted`` / ``foreign`` / ``suspect`` / ``held`` (页面主名无佐证, 未采用) / ``unchecked`` (性别未知时放行、没有作品佐证)."""
    common_films: int = 0
    listed_films: int = 0
    reason: str = ""
    detail: dict[str, Any] = Field(default_factory=dict, sa_column=Column(JSON, nullable=False))
    """其它依据: 页面是否列全、最早日期等."""
    snapshot_fetched_at: str | None = None
    """被判定的原始结果的取得时间 (``Actor.raw[site].fetched_at``)."""
    assessed_at: datetime = Field(default_factory=_utcnow)


class ActorSiteId(SQLModel, table=True):
    """第二层数据: 影片来源 (DMM / r18dev) 署名时给出的女优站点编号, 记在被署名的演员实体上 (同名分人与认改名的依据).

    取自影片刮削时各来源快照里的 ``source_person_id`` (署名名字 -> 该站人物编号); 不改 ``Actor.raw`` (那里是资料站快照, 有无快照决定要不要刮演员).
    一个实体在同一站下出现两个以上不同的编号 = 实体里混了同名的两个人, 查重时这一站不计票.
    """

    __tablename__ = "actor_site_ids"  # type: ignore[assignment]
    __table_args__ = (
        UniqueConstraint("actor_id", "site", "site_person_id", name="uq_actor_site_ids_actor_site_person"),
    )

    id: int | None = Field(default=None, primary_key=True)
    actor_id: int = Field(foreign_key="actors.id", index=True, ondelete="CASCADE")
    site: str
    """给出编号的来源站: ``dmm`` / ``r18dev``."""
    site_person_id: str
    name: str
    """署名时的名字."""
    films: int = 1
    """记录过这个 (实体, 站, 编号) 的影片次数 (每次刮削累加到上限)."""
    first_seen_at: datetime = Field(default_factory=_utcnow)
    last_seen_at: datetime = Field(default_factory=_utcnow)


class ActorCorrection(SQLModel, table=True):
    """第二层数据: 对演员别名与字段的纠正记录 (存量核对脚本的 ``--apply``); 记下原值与依据, 可按这条记录还原."""

    __tablename__ = "actor_corrections"  # type: ignore[assignment]

    id: int | None = Field(default=None, primary_key=True)
    batch_id: str = Field(index=True)
    """同一次执行的批次号 (``--revert --batch`` 按它还原)."""
    actor_id: int = Field(foreign_key="actors.id", index=True, ondelete="CASCADE")
    kind: str
    """``alias`` (别名行移出) / ``field`` (字段回退) / ``provider_id`` (外部编号移出) / ``manual_id`` (用户手工写的外部编号, 只作凭据, 不可还原)."""
    target: str
    """别名, 或字段名."""
    old_value: Any = Field(default=None, sa_column=Column(JSON))
    """别名: 名字; 字段: ``{\"value\": 原值, \"source\": 原来源}``."""
    new_value: Any = Field(default=None, sa_column=Column(JSON))
    old_position: int | None = None
    """别名原来的位置."""
    reason: str = ""
    evidence: dict[str, Any] = Field(default_factory=dict, sa_column=Column(JSON, nullable=False))
    applied_by: str = ""
    created_at: datetime = Field(default_factory=_utcnow)
    reverted_at: datetime | None = None


class Director(SQLModel, table=True):
    """导演. 重刮换名后没有影片关联的旧导演会被自动清掉 (没收藏的; ``DROPPED_FACET_KINDS``, 见 ``db/repos/orphans.py``); 其余无关联的留着, 由维护接口清理."""

    __tablename__ = "directors"  # type: ignore[assignment]

    id: int | None = Field(default=None, primary_key=True)
    name: str = Field(unique=True, nullable=False, index=True)
    #: ``utils/name_key.py::match_key(name)``, 由 ORM 写入事件维护; 只用于判断「是不是同一个」, 不唯一.
    match_key: str = Field(default="", index=True, sa_column_kwargs={"server_default": ""})
    is_favorite: bool = Field(default=False, nullable=False)
    created_at: datetime = Field(default_factory=_utcnow)
    updated_at: datetime = Field(default_factory=_utcnow)


class Tag(SQLModel, table=True):
    """爬取侧标签; 与 UserTag 隔离."""

    __tablename__ = "tags"  # type: ignore[assignment]

    id: int | None = Field(default=None, primary_key=True)
    name: str = Field(unique=True, nullable=False, index=True)
    #: ``utils/name_key.py::match_key(name)``, 由 ORM 写入事件维护; 只用于判断「是不是同一个」, 不唯一.
    match_key: str = Field(default="", index=True, sa_column_kwargs={"server_default": ""})
    # 用户手工状态, 与刮削投影正交: 投影重建只按 name get-or-create.
    is_favorite: bool = Field(default=False, nullable=False)
    created_at: datetime = Field(default_factory=_utcnow)
    updated_at: datetime = Field(default_factory=_utcnow)


class Studio(SQLModel, table=True):
    __tablename__ = "studios"  # type: ignore[assignment]

    id: int | None = Field(default=None, primary_key=True)
    name: str = Field(unique=True, nullable=False, index=True)
    #: ``utils/name_key.py::match_key(name)``, 由 ORM 写入事件维护; 只用于判断「是不是同一个」, 不唯一.
    match_key: str = Field(default="", index=True, sa_column_kwargs={"server_default": ""})
    is_favorite: bool = Field(default=False, nullable=False)
    created_at: datetime = Field(default_factory=_utcnow)
    updated_at: datetime = Field(default_factory=_utcnow)


class Publisher(SQLModel, table=True):
    __tablename__ = "publishers"  # type: ignore[assignment]

    id: int | None = Field(default=None, primary_key=True)
    name: str = Field(unique=True, nullable=False, index=True)
    #: ``utils/name_key.py::match_key(name)``, 由 ORM 写入事件维护; 只用于判断「是不是同一个」, 不唯一.
    match_key: str = Field(default="", index=True, sa_column_kwargs={"server_default": ""})
    is_favorite: bool = Field(default=False, nullable=False)
    created_at: datetime = Field(default_factory=_utcnow)
    updated_at: datetime = Field(default_factory=_utcnow)


class Series(SQLModel, table=True):
    __tablename__ = "series"  # type: ignore[assignment]

    id: int | None = Field(default=None, primary_key=True)
    name: str = Field(unique=True, nullable=False, index=True)
    #: ``utils/name_key.py::match_key(name)``, 由 ORM 写入事件维护; 只用于判断「是不是同一个」, 不唯一.
    match_key: str = Field(default="", index=True, sa_column_kwargs={"server_default": ""})
    is_favorite: bool = Field(default=False, nullable=False)
    #: (fork, 12-21 系列门槛) 系列激活时间: 本库没弃置的影片 >= 2 部时写一次, 之后不清空 (只升不降); 空为「未成系列」.
    #: 部数用查询算 (``db/series_state.py``), 不存死数.
    activated_at: datetime | None = Field(default=None)
    created_at: datetime = Field(default_factory=_utcnow)
    updated_at: datetime = Field(default_factory=_utcnow)


#: 可收藏的分类种类 → 实体模型. 新增可收藏的分类时在此登记, 并在该实体表加 ``is_favorite`` 列;
#: 路由的 400 判定与 repo 的列表达式一律从这里派生, 不另写 kind 名单.
FAVORITE_FACET_ENTITIES: dict[FacetKind, type[Director] | type[Tag] | type[Studio] | type[Publisher] | type[Series]] = {
    FacetKind.DIRECTOR: Director,
    FacetKind.TAG: Tag,
    FacetKind.STUDIO: Studio,
    FacetKind.PUBLISHER: Publisher,
    FacetKind.SERIES: Series,
}

FAVORITE_FACET_KINDS: frozenset[FacetKind] = frozenset(FAVORITE_FACET_ENTITIES)


class FacetRule(SQLModel, table=True):
    """爬取侧分类规则: 单跳 alias 或 block; 按 (kind, source_name) 唯一."""

    __tablename__ = "facet_rules"  # type: ignore[assignment]
    __table_args__ = (UniqueConstraint("kind", "source_name", name="uq_facet_rules_kind_source"),)

    id: int | None = Field(default=None, primary_key=True)
    kind: FacetKind = Field(index=True)
    source_name: str = Field(nullable=False, index=True)
    action: FacetRuleAction = Field()
    target_name: str | None = Field(default=None)
    origin: FacetRuleOrigin = Field(default=FacetRuleOrigin.MANUAL, sa_column_kwargs={"server_default": "MANUAL"})
    """规则来路; 自动重算只动 R18DEV 行, MANUAL 行一律不动."""
    evidence: dict[str, Any] | None = Field(default=None, sa_column=Column(JSON, nullable=True))
    """自动规则的依据 (r18dev 的表与 id、数据包导入时间、代码版本); 手动规则为空."""
    source_key: str | None = Field(default=None, index=True)
    """自动规则来源名的比对键 (``match_key``); 刮削时精确规则与实体都没命中的写法按它找同键的自动规则. 手动规则为空."""
    created_at: datetime = Field(default_factory=_utcnow)
    updated_at: datetime = Field(default_factory=_utcnow)
    operator: str | None = None  # (fork) 经接口写入或改动它的操作者, 见 ``db/operator_stamp.py``


class FacetRuleChange(SQLModel, table=True):
    """「同步片商 / 厂牌名」每次写自动规则时留下的前后值 (新增 / 修改 / 删除各一行), 撤回一次同步时按它把规则恢复原状."""

    __tablename__ = "facet_rule_changes"  # type: ignore[assignment]

    id: int | None = Field(default=None, primary_key=True)
    task_id: int | None = Field(default=None, index=True)
    """做这次改动的 FACET_NAMES_SYNC 任务号 (没有任务号时为空)."""
    kind: FacetKind = Field(index=True)
    source_name: str = Field(nullable=False)
    change: str = Field(nullable=False)
    """``added`` / ``changed`` / ``removed``; 另有 ``run`` 记号行 (``source_name`` 为空): 新版本真跑的同步每类写一行, 用来分辨它与没有前后值记录的旧任务, 撤回时跳过它."""
    before_target: str | None = Field(default=None)
    before_evidence: dict[str, Any] | None = Field(default=None, sa_column=Column(JSON, nullable=True))
    after_target: str | None = Field(default=None)
    after_evidence: dict[str, Any] | None = Field(default=None, sa_column=Column(JSON, nullable=True))
    created_at: datetime = Field(default_factory=_utcnow)


class FacetNameRevert(SQLModel, table=True):
    """撤回过某次同步的「撤销过」标记: 名字的比对键落在 ``name_keys`` 里的牌子, 之后的同步一律跳过 (不动规则、不改名), 清掉这行才重新处理."""

    __tablename__ = "facet_name_reverts"  # type: ignore[assignment]

    id: int | None = Field(default=None, primary_key=True)
    kind: FacetKind = Field(index=True)
    task_id: int | None = Field(default=None, index=True)
    """被撤回的 FACET_NAMES_SYNC 任务号."""
    name_keys: list[str] = Field(default_factory=list, sa_column=Column(JSON, nullable=False))
    """那次同步改过的名字 (改前改后的写法、规则的来源名与目标) 的比对键."""
    names_sample: list[str] = Field(default_factory=list, sa_column=Column(JSON, nullable=False))
    """给人看的名字样例 (最多 50 个)."""
    created_at: datetime = Field(default_factory=_utcnow)


class FacetFilmRule(SQLModel, table=True):
    """逐片结论: 这部片 (``metadata_id``) 的片商 / 发行商字段里写着 ``source_name`` 时改成 ``target_name``.

    「同步片商 / 厂牌名」把名字按片各改成自己牌子的显示名之后, 重刮会把站点原样的写法写回来; 这张表让刮削写入与导入套用这个结论.
    键是 (kind, metadata_id, source_name): 只管这一部片, 不会变成名字级规则 (同名的另一部片指向别的牌子时不受影响).
    """

    __tablename__ = "facet_film_rules"  # type: ignore[assignment]
    __table_args__ = (UniqueConstraint("kind", "metadata_id", "source_name", name="uq_facet_film_rules_key"),)

    id: int | None = Field(default=None, primary_key=True)
    kind: FacetKind = Field(index=True)
    metadata_id: int = Field(index=True)
    source_name: str = Field(nullable=False)
    target_name: str = Field(nullable=False)
    task_id: int | None = Field(default=None, index=True)
    """写下 (或最后一次改写) 这条结论的 FACET_NAMES_SYNC 任务号."""
    previous_target: str | None = Field(default=None)
    """这条结论被同一部片、同一来源名的新结论改写前的目标 (撤回时改回; 空表示这次是新建的, 撤回就删)."""
    previous_task_id: int | None = Field(default=None)
    """改写前这条结论的任务号 (撤回改回旧目标时一并恢复, 这样按「从最新往回撤」的顺序撤完不留残留)."""
    created_at: datetime = Field(default_factory=_utcnow)


class FacetFilmRuleRemoval(SQLModel, table=True):
    """同步写逐片结论时删掉的兄弟结论 (同一部片同一字段、来源名恰好等于新目标的那一行): 撤回那次同步时按它补回.

    ``upsert_film_rules`` 删这种结论是因为它会把新值又改回去; 删之前没有记录的话, 撤回只能恢复那次新建 / 改写的结论, 被删的补不回来.
    撤回时只在这部片这个来源名现在没有结论的情况下补回; 影片删除、手动写入取代结论时这些记录一并清掉.
    """

    __tablename__ = "facet_film_rule_removals"  # type: ignore[assignment]

    id: int | None = Field(default=None, primary_key=True)
    kind: FacetKind = Field(index=True)
    metadata_id: int = Field(index=True)
    source_name: str = Field(nullable=False)
    target_name: str = Field(nullable=False)
    """被删的结论的目标."""
    task_id: int | None = Field(default=None)
    """被删的结论原来的任务号."""
    previous_target: str | None = Field(default=None)
    previous_task_id: int | None = Field(default=None)
    removed_by_task_id: int = Field(index=True)
    """删掉它的 FACET_NAMES_SYNC 任务号."""
    created_at: datetime = Field(default_factory=_utcnow)


class TagTranslation(SQLModel, table=True):
    """标签译名表: 同一个原文 (按比对键) 在同一目标语言下固定同一个译名.

    只存影片类型标签的译名; ``Metadata.tags`` 里是译文, 原文留在 ``raw`` 的站点快照里.
    """

    __tablename__ = "tag_translations"  # type: ignore[assignment]
    __table_args__ = (UniqueConstraint("source_key", "target_lang", name="uq_tag_translations_key_lang"),)

    id: int | None = Field(default=None, primary_key=True)
    source: str = Field(nullable=False, index=True)
    """规范原文: 第一次翻译时的写法."""
    source_key: str = Field(nullable=False, index=True)
    """``utils/name_key.py::match_key(source)``."""
    translated: str = Field(nullable=False, index=True)
    target_lang: Language = Field(nullable=False)
    manual: bool = Field(default=False, nullable=False)
    """用户改过; 为假表示翻译器给出的译名."""
    created_at: datetime = Field(default_factory=_utcnow)
    updated_at: datetime = Field(default_factory=_utcnow)
    operator: str | None = None  # (fork) 经接口写入或改动它的操作者, 见 ``db/operator_stamp.py``


class GenreMapping(SQLModel, table=True):
    """标签写法到 JavLibrary 类别表的映射; 同一个比对键 (先折新字体) 只有一行, 手动行优先且不被自动写入覆盖."""

    __tablename__ = "genre_mappings"  # type: ignore[assignment]

    id: int | None = Field(default=None, primary_key=True)
    match_key: str = Field(nullable=False, unique=True, index=True)
    """``parsing/genre_canon.py::genre_key(source_name)``."""
    source_name: str = Field(nullable=False)
    action: GenreMappingAction = Field(index=True)
    code: str | None = Field(default=None)
    """``map`` 的类别代码; ``review`` 时是建议类别 (不生效)."""
    keep_name: str | None = Field(default=None)
    """``keep`` 的规范名."""
    origin: GenreMappingOrigin = Field(index=True)
    confidence: float = Field(default=1.0)
    reason: str = Field(default="", sa_column_kwargs={"server_default": ""})
    raw_names: list[str] = Field(
        default_factory=list, sa_column=Column(JSON, nullable=False, server_default=text("'[]'"))
    )
    """这个落库名字是从哪些原文翻出来的 (待审行: 影片上可能还留着原文, 改判生效时按原文一并找影片)."""
    created_at: datetime = Field(default_factory=_utcnow)
    updated_at: datetime = Field(default_factory=_utcnow)
    operator: str | None = None  # (fork) 经接口写入或改动它的操作者, 见 ``db/operator_stamp.py``


class LearnedGenre(SQLModel, table=True):
    """从 JavLibrary 作品页学到的类别: 类别页 (genres.php) 没列出、内置类别表里也没有的「隐藏类别」.

    标签收敛把它当类别表的扩展 (认得名字、显示名取 ``name``), 之后以此为据并入内置表.
    """

    __tablename__ = "learned_genres"  # type: ignore[assignment]

    code: str = Field(primary_key=True)
    """JavLibrary 的类别代码 (``vl_genre.php?g=`` 的值)."""
    name: str = Field(nullable=False)
    """作品页上当时那种语言页给出的名字 (默认简中)."""
    kind: str = Field(default="content", sa_column_kwargs={"server_default": "content"})
    """``content`` 或 ``attr`` (名字命中属性写法时)."""
    source: str = Field(default="javlibrary", sa_column_kwargs={"server_default": "javlibrary"})
    first_number: str = Field(default="", sa_column_kwargs={"server_default": ""})
    """首次见到它的影片番号."""
    created_at: datetime = Field(default_factory=_utcnow)


class GenreNameOverride(SQLModel, table=True):
    """用户在界面改的类别中文显示名, 覆盖内置值; 删行即恢复默认."""

    __tablename__ = "genre_name_overrides"  # type: ignore[assignment]

    code: str = Field(primary_key=True)
    zh_cn: str | None = Field(default=None)
    zh_tw: str | None = Field(default=None)
    updated_at: datetime = Field(default_factory=_utcnow)


class MetadataActor(SQLModel, table=True):
    __tablename__ = "metadata_actors"  # type: ignore[assignment]
    # 主键 (metadata_id, X) 只能从条目侧定位; 反向索引供按 X 筛选、计数与删 X 时的外键检查.
    __table_args__ = (Index("ix_metadata_actors_actor_id", "actor_id", "metadata_id"),)

    metadata_id: int = Field(foreign_key="metadata.id", primary_key=True, ondelete="CASCADE")
    actor_id: int = Field(foreign_key="actors.id", primary_key=True)
    position: int = Field(default=0)


class MetadataDirector(SQLModel, table=True):
    __tablename__ = "metadata_directors"  # type: ignore[assignment]
    __table_args__ = (Index("ix_metadata_directors_director_id", "director_id", "metadata_id"),)

    metadata_id: int = Field(foreign_key="metadata.id", primary_key=True, ondelete="CASCADE")
    director_id: int = Field(foreign_key="directors.id", primary_key=True)
    position: int = Field(default=0)


class MetadataTag(SQLModel, table=True):
    __tablename__ = "metadata_tags"  # type: ignore[assignment]
    __table_args__ = (Index("ix_metadata_tags_tag_id", "tag_id", "metadata_id"),)

    metadata_id: int = Field(foreign_key="metadata.id", primary_key=True, ondelete="CASCADE")
    tag_id: int = Field(foreign_key="tags.id", primary_key=True)
    position: int = Field(default=0)


# --- 用户注解 (与爬取数据隔离) ---


class UserTag(SQLModel, table=True):
    """用户标签; 刮削路径永不触碰."""

    __tablename__ = "user_tags"  # type: ignore[assignment]

    id: int | None = Field(default=None, primary_key=True)
    name: str = Field(unique=True, nullable=False, index=True)
    created_at: datetime = Field(default_factory=_utcnow)
    updated_at: datetime = Field(default_factory=_utcnow)


class MetadataUserTag(SQLModel, table=True):
    __tablename__ = "metadata_user_tags"  # type: ignore[assignment]
    __table_args__ = (Index("ix_metadata_user_tags_user_tag_id", "user_tag_id", "metadata_id"),)

    metadata_id: int = Field(foreign_key="metadata.id", primary_key=True, ondelete="CASCADE")
    user_tag_id: int = Field(foreign_key="user_tags.id", primary_key=True, ondelete="CASCADE")


class ActorUserTag(SQLModel, table=True):
    """演员与用户标签的挂载关系; 与 ``MetadataUserTag`` 同形, 不保序."""

    __tablename__ = "actor_user_tags"  # type: ignore[assignment]
    __table_args__ = (Index("ix_actor_user_tags_user_tag_id", "user_tag_id", "actor_id"),)

    actor_id: int = Field(foreign_key="actors.id", primary_key=True, ondelete="CASCADE")
    user_tag_id: int = Field(foreign_key="user_tags.id", primary_key=True, ondelete="CASCADE")


class Comment(SQLModel, table=True):
    """``updated_at`` 晚于 ``created_at`` 表示正文被编辑过; 未编辑时两列相等."""

    __tablename__ = "comments"  # type: ignore[assignment]

    id: int | None = Field(default=None, primary_key=True)
    metadata_id: int = Field(foreign_key="metadata.id", index=True, ondelete="CASCADE")
    body: str = Field(nullable=False)
    created_at: datetime = Field(default_factory=_utcnow)
    updated_at: datetime = Field(default_factory=_utcnow)


class NfoReviewStatus(StrEnum):
    PENDING = "pending"
    """大模型未启用、把握不足或调用失败, 等待人工; 期间条目暂用旧 NFO 的值."""
    LLM = "llm"
    MANUAL = "manual"
    SUPERSEDED = "superseded"
    """(fork) 历史行: 重算后不再有冲突, 或被新一条替代 (原因与时间见 ``reason``). 不删, 不算待处理, 不参与任何判定."""


class NfoReviewChoice(StrEnum):
    NFO = "nfo"
    ONLINE = "online"
    UNION = "union"
    """仅列表字段: 两边合并去重."""
    CUSTOM = "custom"
    """人工另填的值; 或大模型选了「多数站的值」(值由各站原值重算, 见 ``FieldComparison.majority``)."""


LOCKED_FIELD_NOTE = "字段被手改, 待人工 (按来源顺序重定需先解锁)"
"""按来源顺序定值时发现字段锁不是导入留下的 (用户手改过): 保留的待审行写它作理由, 不再算「没经过大模型」."""

RULE_REASON_PREFIX = "规则:"
"""规则定值的字段审核 (``LLM`` 状态、``confidence`` 为空) 的 ``reason`` 前缀; 这类行不加锁."""

RULE_REVIEW_RELEASE = "发售日单一来源"
RULE_REVIEW_EDITION = "版次待定"
RULE_REVIEW_MALE = "男演员待审"
RULE_REVIEW_LEGACY_ONLY = "旧 NFO 演员待审"
RULE_REVIEW_SERIES_FIRST = "补认第一部待审"
RULE_REVIEW_SERIES_LETTER = "单字母系列名待审"
"""(fork) 聚合规则直接转人工的待审行 (没有旧 NFO 也建; ``reason`` 以 ``规则: <标记>`` 开头, 重刮时只替换这类行)."""


class NfoFieldReview(SQLModel, table=True):
    """旧 NFO 导入时一个冲突字段的判定记录; 只记两边都有值且不一致的字段.

    同一条目同一字段只有一行, 重新导入时整行替换. 规则层就能定的字段不入表.
    """

    __tablename__ = "nfo_field_reviews"  # type: ignore[assignment]
    # (fork) 每部每字段至多一条当前行; 历史行 (``SUPERSEDED``) 不受限.
    __table_args__ = (
        Index(
            "uq_nfo_field_reviews_current",
            "metadata_id",
            "field",
            unique=True,
            sqlite_where=text("status != 'SUPERSEDED'"),
        ),
    )

    id: int | None = Field(default=None, primary_key=True)
    metadata_id: int = Field(foreign_key="metadata.id", index=True, ondelete="CASCADE")
    field: MetadataField
    status: NfoReviewStatus = Field(index=True)
    choice: NfoReviewChoice | None = None
    """``PENDING`` 时为 None."""
    nfo_value: str | int | list[str] | None = Field(default=None, sa_column=Column(JSON))
    online_value: str | int | list[str] | None = Field(default=None, sa_column=Column(JSON))
    evidence: dict[str, str | int | list[str]] = Field(default_factory=dict, sa_column=Column(JSON))
    """网上各站的原值, 按站点名."""
    confidence: float | None = None
    """大模型给出的把握程度; 未经大模型时为 None."""
    reason: str = ""
    created_at: datetime = Field(default_factory=_utcnow)
    updated_at: datetime = Field(default_factory=_utcnow)
    operator: str | None = None  # (fork) 经接口写入或改动它的操作者, 见 ``db/operator_stamp.py``


class UnmaskRecord(SQLModel, table=True):
    """影片一个字段的打码 (和谐) 还原记录: 每处的判定、依据与待审项. 只追加: 重刮再判时这部原有的当前行标
    ``superseded_at``、新结果另起一行; 与当前行完全相同的结果不重复写. ``superseded_at`` 为空的是当前有效的.

    形状见 ``aggregate/unmask.py::FieldUnmask`` (``field=tags`` 时见 ``aggregate/unmask_tags.py::TagRestore``);
    ``original`` / ``restored`` 是日文原文还原前后 (简介入库的是译文).
    """

    __tablename__ = "unmask_records"  # type: ignore[assignment]
    __table_args__ = (
        # 每部每字段至多一条当前行 (部分唯一索引, 已取代的不算).
        Index(
            "uq_unmask_records_current",
            "metadata_id",
            "field",
            unique=True,
            sqlite_where=text("superseded_at IS NULL"),
        ),
    )

    id: int | None = Field(default=None, primary_key=True)
    metadata_id: int = Field(foreign_key="metadata.id", index=True, ondelete="CASCADE")
    """条目 id (不是番号)."""
    field: MetadataField
    original: str
    original_hash: str = Field(default="", sa_column_kwargs={"server_default": ""})
    """``original`` 的 sha256 前 16 位 (十六进制), 按原文查同一份输入算过的记录."""
    restored: str
    spans: list[dict[str, Any]] = Field(default_factory=list, sa_column=Column(JSON, nullable=False))
    pending: int = Field(default=0, index=True)
    """待审处数."""
    lexicon_version: str = Field(default="", sa_column_kwargs={"server_default": ""})
    """判定时用的词表版本 (词表文件摘要); 词表改了据此找出按旧词表算的记录重算."""
    code_version: str = Field(default="", sa_column_kwargs={"server_default": ""})
    """判定时的 amane 版本."""
    created_at: datetime = Field(default_factory=_utcnow)
    superseded_at: datetime | None = Field(default=None, index=True)
    """被后来的判定取代的时间; 为空的是当前有效的记录."""


class UnmaskDecision(SQLModel, table=True):
    """打码还原的人工判定 (第二层): 一处打码填什么、保留, 或一个被删的类别不补. 只追加: 改判时新起一行,
    旧行补 ``superseded_at`` 与 ``superseded_by`` (新行 id); ``superseded_at`` 为空的是当前判定.

    刮削时读这部的当前判定套进还原 (``aggregate/unmask.py`` 按原文哈希对上才套), 重刮不丢; 不改 ``metadata.raw``.
    以后连同 ``unmask_records`` 迁进 lineage.db, 列不变.
    """

    __tablename__ = "unmask_decisions"  # type: ignore[assignment]
    __table_args__ = (
        # 同一处 (同一份原文的同一位置, 或同一类别) 至多一条当前判定.
        Index(
            "uq_unmask_decisions_current",
            "metadata_id",
            "field",
            "original_sha256",
            "start",
            "masked",
            unique=True,
            sqlite_where=text("superseded_at IS NULL"),
        ),
    )

    id: int | None = Field(default=None, primary_key=True)
    metadata_id: int = Field(foreign_key="metadata.id", index=True, ondelete="CASCADE")
    field: MetadataField
    original_sha256: str
    """判定针对的那份原文 (还原前) 的 sha256; 标签为空串 (类别判定不随原文变)."""
    source: str | None = None
    """原文的来源键 (``site`` 或 ``site:lang``), 追到第一层用."""
    source_payload_sha256: str | None = None
    """那份来源快照的哈希 (取法同 ``raw_archive.payload_sha256``: 去掉 ``_`` 开头的标记再算)."""
    start: int
    """打码在原文里的起点下标; 标签为 -1."""
    masked: str
    """打码字; 标签为类别代码."""
    action: UnmaskDecisionAction
    fill: str | None = None
    """只在 ``action=fill`` 时有值."""
    decided_by: str = "user"
    """谁定的: ``user`` 或具体的审核入口."""
    note: str | None = None
    code_version: str = ""
    created_at: datetime = Field(default_factory=_utcnow)
    superseded_at: datetime | None = Field(default=None, index=True)
    superseded_by: int | None = None
    """取代它的新行 id."""


class CostarStatus(StrEnum):
    ADOPTED = "adopted"
    """至少两个独立来源 (站点组) 列了 (或用户采纳了), 已补进名单."""
    SOURCE_GONE = "source_gone"
    """用户采纳了, 但最近一次刮削各来源里都找不到他, 没补进名单 (来源又列他时自动回到 ``ADOPTED``)."""
    PENDING = "pending"
    """等人看: 只有一个独立来源列了 (没补进名单), 或名字在演员库里对应多个实体 (``identity_ambiguous``; 指认待审时人已在名单里, 见 ``reason``)."""
    REVOKED = "revoked"
    """用户撤回: 之后的重刮不再补这个人, 也不再进待审."""
    WITHDRAWN = "withdrawn"  # (fork) 重审撤回: 不再是待审 (原因见重审日志), 之后重刮照常重算


class CostarRecord(SQLModel, table=True):
    """第二层数据: 名单不空时, 主名单之外的非男共演 (别的来源列了) 的处置与依据. 各来源的原始名单仍在 ``Metadata.raw`` (第一层), 不因此改动.

    每次刮削按当时的 raw 重算, 整组替换 (``revoked`` 行保留, 它是用户的决定). ``(metadata_id, name)`` 唯一.
    判定规则见 ``aggregate/rescue.py::judge_costar``.
    """

    __tablename__ = "costar_records"  # type: ignore[assignment]
    __table_args__ = (UniqueConstraint("metadata_id", "name", name="uq_costar_records_metadata_name"),)

    id: int | None = Field(default=None, primary_key=True)
    metadata_id: int = Field(foreign_key="metadata.id", index=True, ondelete="CASCADE")
    name: str
    """共演的名字 (第一个给出他的来源里的写法)."""
    status: CostarStatus = Field(index=True)
    reason: str | None = None
    """``PENDING`` 时为 ``aggregate.rescue.CostarReason`` 里的待审原因 (``single_source`` / ``identity_ambiguous`` / ``possible_rename`` 等); 用户采纳的 ``ADOPTED`` 为 ``approved``; 其余为空.

    ``identity_ambiguous`` 有两种: 只有一个站点组列了、名字又是几个实体共有的 (没补); 两个以上站点组列了或各站写法不同、人已在名单里,
    但演员库几个实体都有这个名字、本片证据定不出是谁的「指认待审」(采纳 = 认可落库挂到的实体, 撤回 = 不是这个人、之后不再补)."""
    sources: list[str] = Field(default_factory=list, sa_column=Column(JSON, nullable=False))
    """给出他的来源键."""
    groups: list[str] = Field(default_factory=list, sa_column=Column(JSON, nullable=False))
    """给出他的站点组 (独立来源数 = 组数; dmm 与 r18dev 同组)."""
    written: dict[str, str] = Field(default_factory=dict, sa_column=Column(JSON, nullable=False))
    """来源键 -> 该来源里的写法."""
    basis: str | None = None
    """(fork) 判定依据的文字说明, 待审页显示给人看; 没有的留空."""
    code_version: str = Field(default="", sa_column_kwargs={"server_default": ""})
    created_at: datetime = Field(default_factory=_utcnow)
    updated_at: datetime = Field(default_factory=_utcnow)


class ReviewSuggestionKind(StrEnum):
    COSTAR = "costar"
    """共演待审 (``costar_records``): 主体 = (影片 id, 名字); 结论 ``adopt`` 补进名单 / ``reject`` 不补."""
    ACTOR_SOURCE = "actor_source"
    """演员资料来源待审 (``actor_field_reviews`` 里 ``source:<站>``): 主体 = (演员 id, 字段); 结论 ``same`` 是同一人 / ``other`` 不是 (不采用)."""


class ReviewSuggestion(SQLModel, table=True):
    """(fork) 大模型对一条待审的建议 (第二层): 把握度够高的进审核页的「建议批量确认」, 一键确认整批; 每条记着依据 (理由、模型、时间),
    确认后仍走各审核页自己的决定 (共演采纳 / 撤回, 演员来源保留现值), 可照常撤回. 按待审行的自然键关联, 不按行 id (待审行整组替换时 id 会变)."""

    __tablename__ = "review_suggestions"  # type: ignore[assignment]
    __table_args__ = (UniqueConstraint("kind", "subject_id", "subject_key", name="uq_review_suggestions_subject"),)

    id: int | None = Field(default=None, primary_key=True)
    kind: ReviewSuggestionKind = Field(index=True)
    subject_id: int
    """共演: 影片 id; 演员来源: 演员 id."""
    subject_key: str
    """共演: 名字; 演员来源: 字段 (``source:<站>``)."""
    choice: str
    confidence: float
    reason: str = ""
    model: str | None = None
    created_at: datetime = Field(default_factory=_utcnow)
    """建议的时间: 早于待审行的 ``updated_at`` (待审行之后被重算过) 的建议不再采用, 要重新问."""


class SeriesFolderReviewStatus(StrEnum):
    PENDING = "pending"
    RESOLVED = "resolved"


class SeriesFolderResolution(StrEnum):
    SOURCE_CHANGED = "source_changed"
    """换源后系列与文件夹一致."""
    KEEP_FOLDER = "keep_folder"
    """系列改写为文件夹名."""
    ACCEPT_NEW = "accept_new"
    """接受新系列, 视频随之移入新系列文件夹."""


class SeriesFolderReview(SQLModel, table=True):
    """整理前校验发现「系列文件夹」与条目系列不一致而暂不整理的文件; 每个文件只有一行."""

    __tablename__ = "series_folder_reviews"  # type: ignore[assignment]

    id: int | None = Field(default=None, primary_key=True)
    media_file_id: int = Field(foreign_key="media_files.id", unique=True, ondelete="CASCADE")
    metadata_id: int = Field(foreign_key="metadata.id", index=True, ondelete="CASCADE")
    folder_name: str
    series: str | None = None
    studio: str | None = None
    publisher: str | None = None
    """series / studio / publisher 是拦下时的快照."""
    status: SeriesFolderReviewStatus = Field(index=True)
    resolution: SeriesFolderResolution | None = None
    """``PENDING`` 时为 None."""
    approved_series: str | None = None
    """``ACCEPT_NEW`` 时记下批准的系列值; 系列再变就不再算批准."""
    group_id: int | None = Field(default=None, index=True)
    """拦下它的整理所属的请求分组 (任务页按组聚合「等审核」); 放行后建的整理回到这一组."""
    created_at: datetime = Field(default_factory=_utcnow)
    updated_at: datetime = Field(default_factory=_utcnow)


class DuplicateReviewStatus(StrEnum):
    PENDING = "pending"
    RESOLVED = "resolved"


class DuplicateResolution(StrEnum):
    REPLACE = "replace"
    """库里已有的文件移入回收目录, 被拦下的文件继续整理."""
    KEEP_OLD = "keep_old"
    """被拦下的文件移入回收目录."""
    KEEP_BOTH = "keep_both"
    """两份都保留, 被拦下的文件继续整理."""
    SOURCE_CHANGED = "source_changed"
    """已无重复 (已有文件被删除或换了条目)."""
    DIFFERENT_FILMS = "different_films"
    """两个文件是同号的两部不同的片: 被拦下的文件重新绑定兄弟条目, 两个文件都重新刮削."""


class DuplicateReview(SQLModel, table=True):
    """整理前查重发现库里已有同番号同版本的文件而暂不整理的文件; 每个文件只有一行.

    两个文件外键均为 SET NULL: ``KEEP_OLD`` 会删除被拦下文件的行, 记录仍须留在「已处理」里,
    此时用 ``path`` / ``other_path`` 快照显示.
    """

    __tablename__ = "duplicate_reviews"  # type: ignore[assignment]

    id: int | None = Field(default=None, primary_key=True)
    media_file_id: int | None = Field(default=None, foreign_key="media_files.id", unique=True, ondelete="SET NULL")
    """被拦下的文件."""
    other_media_file_id: int | None = Field(default=None, foreign_key="media_files.id", ondelete="SET NULL")
    """库里已有的文件; 有多个候选时取 id 最小的一个."""
    metadata_id: int = Field(foreign_key="metadata.id", index=True, ondelete="CASCADE")
    path: str
    other_path: str
    """两份文件路径的快照: hold 时写入, resolve 时更新."""
    status: DuplicateReviewStatus = Field(index=True)
    resolution: DuplicateResolution | None = None
    """``PENDING`` 时为 None."""
    approved_other_ids: list[int] | None = Field(default=None, sa_column=Column(JSON, nullable=True))
    """``KEEP_BOTH`` 时记下批准时的全部候选 id; 之后出现新的候选就重新拦下."""
    group_id: int | None = Field(default=None, index=True)
    """拦下它的整理所属的请求分组 (任务页按组聚合「等审核」); 放行后建的整理回到这一组."""
    created_at: datetime = Field(default_factory=_utcnow)
    updated_at: datetime = Field(default_factory=_utcnow)


class IdentityReviewStatus(StrEnum):
    PENDING = "pending"
    RESOLVED = "resolved"


class IdentityVerdict(StrEnum):
    """为什么旧 NFO 导入没能确认「视频就是刮到的这部片」."""

    NO = "no"
    """大模型判定不是同一部."""
    UNDECIDED = "undecided"
    """大模型无法判断, 或请求失败 / 答复无法解析."""
    LOW_CONFIDENCE = "low_confidence"
    """大模型判定是同一部, 但把握低于 ``nfo_import.min_confidence``."""
    UNAVAILABLE = "unavailable"
    """没有可用的大模型裁决器."""
    DURATION = "duration"
    """片长核对没过: 文件实际时长之和与影片标称片长 (``Metadata.runtime``) 相差超出容差. 与旧 NFO 导入无关, 不送大模型重试."""


class IdentityReviewKind(StrEnum):
    """身份审核的来源; 同一个文件可以同时有两种, 各管各的."""

    NFO = "nfo"
    """旧 NFO 导入没能确认视频就是刮到的这部片."""
    DURATION = "duration"
    """一份副本 (多段 CD 合计) 的实际片长与标称片长不符; 审核挂在这份副本编号最小的文件上, 门卡拦这份副本的全部文件."""


class IdentityResolution(StrEnum):
    CONFIRMED = "confirmed"
    """人工放行整理 (「只放行整理」): 不改变身份判定, 只让这个文件不再被这条待审拦着."""
    NFO = "nfo"
    """人工确认视频就是旧 NFO 那部 (用户本人的判断): 下次刮削按用户强度排除与旧 NFO 对立的站."""
    ONLINE = "online"
    """人工确认视频就是网上那部: 扣着 / 被排除的站放行当支持方 (按站记指纹), 旧 NFO 在这几站上不作判据."""
    RECHECKED = "recheck_passed"
    """重新刮削后判定是同一部 (或已无明显差别)."""


class IdentityReview(SQLModel, table=True):
    """视频是不是刮到的这部片没能确认 (旧 NFO 与网上差别很大, 或实际片长与标称片长不符): 暂不整理, 待人工确认; 每个文件每种来源 (``kind``) 只有一行."""

    __tablename__ = "identity_reviews"  # type: ignore[assignment]
    __table_args__ = (UniqueConstraint("media_file_id", "kind", name="uq_identity_reviews_media_file_kind"),)

    id: int | None = Field(default=None, primary_key=True)
    media_file_id: int = Field(foreign_key="media_files.id", ondelete="CASCADE")
    kind: IdentityReviewKind = Field(default=IdentityReviewKind.NFO)
    metadata_id: int = Field(foreign_key="metadata.id", index=True, ondelete="CASCADE")
    verdict: IdentityVerdict | None = None
    """大模型的判定; 待确认的行一定有值. 结案为 ``recheck_passed`` 时清空 (旧结论搬进 ``prior_findings``), 不再冒充现状."""
    confidence: float | None = None
    """大模型给出的把握程度; 没有判断时为 None."""
    reason: str = ""
    """大模型的理由."""
    file_duration: float | None = None
    """判定时视频文件的实际时长 (秒)."""
    difference_reasons: list[str] = Field(default_factory=list, sa_column=Column(JSON, nullable=False))
    """触发身份核对的差别规则 (``DifferenceReason`` 的值)."""
    differences: list[dict[str, Any]] = Field(default_factory=list, sa_column=Column(JSON, nullable=False))
    """差异摘要: 每项 ``{"field", "nfo", "online"}``."""
    status: IdentityReviewStatus = Field(index=True)
    resolution: IdentityResolution | None = None
    group_id: int | None = Field(default=None, index=True)
    #: 用户点「是旧 NFO 那部 / 是网上那部」前的状态 (status / resolution / 被这次点击放行的 raw 快照键), 撤销时按它恢复.
    prev_state: dict[str, Any] | None = Field(default=None, sa_column=Column(JSON, nullable=True))
    """拦下它的任务所属的请求分组 (任务页按组聚合「等审核」); 放行后建的整理回到这一组."""
    #: 结案为 ``recheck_passed`` 时从本行清掉的旧结论, 按结案先后追加, 只留作追溯 (处理留记录, 不覆盖原始). 每项:
    #: ``verdict`` / ``confidence`` / ``reason`` / ``file_duration`` / ``difference_reasons`` / ``differences`` / ``settled_at``.
    prior_findings: list[dict[str, Any]] | None = Field(default=None, sa_column=Column(JSON, nullable=True))
    created_at: datetime = Field(default_factory=_utcnow)
    updated_at: datetime = Field(default_factory=_utcnow)
    operator: str | None = None  # (fork) 经接口写入或改动它的操作者, 见 ``db/operator_stamp.py``


INTENT_MOVING = "move"


class DiscardPack(SQLModel, table=True):
    """(fork) 弃置时写出的每个压缩包 (视频 rar / ``.data`` / ``.internal``) 的登记: 在哪、用哪把钥匙.

    与影片没有外键: 「删除弃置片数据」和撤销弃置都不删行 —— 包还在 115 上, 钥匙不能因为软件里没了记录就被删掉.
    """

    __tablename__ = "discard_packs"  # type: ignore[assignment]
    __table_args__ = (UniqueConstraint("path", "key_id"),)

    id: int | None = Field(default=None, primary_key=True)
    number: str
    variant: str = ""
    kind: str
    """``video`` / ``data`` / ``internal`` (``DiscardPackKind``)."""
    path: str
    """路径加钥匙唯一: 同一路径用别的钥匙重写时旧行保留 (``replaced``), 旧包可能已经上传走了."""
    key_id: str | None = None
    password_id: str | None = None
    """密码指纹; 没加密两项都空."""
    written_at: datetime = Field(default_factory=_utcnow)
    state: str = Field(default="active", sa_column_kwargs={"server_default": "active"})
    """``writing`` 打包前先占住钥匙; ``active`` 正式登记; ``replaced`` 同一路径被别的钥匙重写过;
    ``restore_pending`` (``.internal``) 撤销弃置时没还原成, 等用户补做."""
    retired_at: datetime | None = None
    """用户确认这个包在 115 上已删除的时间; 退役的包不再占着钥匙."""
    size: int | None = Field(default=None, sa_type=BigInteger)
    sha1: str | None = None
    """写包并核对通过后记下的字节数与 SHA-1 (大写十六进制, 同 ``Cloud115File.sha1``). 早于这两列的旧包与启动补登记的行为空."""
    remote_id: str | None = None
    remote_path: str | None = None
    uploaded_at: datetime | None = None
    """包在 115 上的文件 id (同 ``Cloud115File.id``)、完整路径 (同 ``Cloud115File.path``) 与上传核对完的时间: 由上传方经
    ``record_discard_pack_upload`` 填 (实际上传的文件与 ``sha1`` 一致才收), 弃置流程不写. 本机那份之后移走不影响这一行; 同一位置重新写了包时三项清空."""


INTENT_SIDECARS_PENDING = "sidecars_pending"


class OrganizeIntent(SQLModel, table=True):
    """整理要挪动一个文件的意图记录: 移动前写入, 路径提交 (或确认没挪) 后清除; 每个文件只有一行.

    关停或崩溃把整理打断在「文件已挪、数据库未提交」时, 启动对账按它补提交路径.
    不设外键: 库内行被删除时记录必须留着 (撤销放回后对账才找得到); 它占着的编号新行不取 (``reserved_media_id``).
    """

    __tablename__ = "organize_intents"  # type: ignore[assignment]

    id: int | None = Field(default=None, primary_key=True)
    media_file_id: int = Field(unique=True)
    source_path: str
    dest_path: str
    """视频的目标路径 (``video_dest`` 的结果)."""
    library_root: str
    """提交路径用的库根: 整理到别的库时是去向库的根."""
    dest_library_id: int | None = None
    move_mode: str | None = None
    """挪动方式 (``MoveMode`` 的值): 对账时只有「移动」才会补删源, 复制 / 链接方式两边都在是正常状态."""
    phase: str = Field(default="move", sa_column_kwargs={"server_default": "move"})
    """``move``: 挪动前写入, 路径提交后清除. ``sidecars_pending``: 对账已把路径补提交, 但 NFO / 链接 / 图片 / 字幕
    还没写全, 记录保留到补排的整理成功落盘才清除 (用户在启动询问里丢弃补排的整理也不会丢掉这个标记, 下次启动再排)."""
    created_at: datetime = Field(default_factory=_utcnow)


class OrganizeHistory(SQLModel, table=True):
    """一次成功的整理 (视频已挪到新路径并提交) 留下的持久记录: 视频从哪里来.

    ``OrganizeIntent`` 提交后即清除, 没有「从哪来」的记录; 清除整理后留下的旧文件需要知道源目录, 因此另记一行.
    只追加, 不随影片行删除而删除 (无外键): 影片行被刷新删掉后记录仍说明当时的来源. 同一文件被再次整理产生新的一行,
    清除只认每个文件最近的一行.
    """

    __tablename__ = "organize_history"  # type: ignore[assignment]

    id: int | None = Field(default=None, primary_key=True)
    media_file_id: int = Field(index=True)
    metadata_id: int | None = None
    number: str | None = None
    source_library_id: int = Field(index=True)
    source_path: str
    """整理前视频所在的路径."""
    dest_path: str
    """整理后视频的路径."""
    dest_library_id: int | None = None
    organized_at: datetime = Field(default_factory=_utcnow)
    """整理提交的时刻; 源目录里修改时间晚于它的文件不是旧资源, 清除时跳过."""
    cleaned_at: datetime | None = None
    """旧文件清除完成的时刻; 空表示还没清除."""
    cleanup_batch: str | None = None
    """清除时挪进回收目录的批次目录名."""
    backfilled: bool = Field(default=False, sa_column_kwargs={"server_default": "0"})
    """由整理工作记录 (CSV) 补读而来, 不是整理时写下的."""


class ScrapeProvenance(SQLModel, table=True):
    """影片的刮削来历: 各步骤最近一次执行时的设置指纹与代码版本; 每部影片一行.

    步骤表与指纹口径见 ``observability/provenance.py``; 各步骤独立更新, 没执行过的步骤没有条目.
    """

    __tablename__ = "scrape_provenance"  # type: ignore[assignment]

    metadata_id: int = Field(primary_key=True, foreign_key="metadata.id", ondelete="CASCADE")
    code_version: str
    """最近一次写入时的代码版本 (``build_info.code_version``)."""
    task_id: int | None = None
    """最近一次写入的任务; 任务行清理后仍保留该编号."""
    updated_at: datetime = Field(default_factory=_utcnow)
    stages: dict[str, dict[str, Any]] = Field(default_factory=dict, sa_column=Column(JSON, nullable=False))
    """步骤 -> ``{fingerprint, at, task_id, code_version}``."""
    values: dict[str, dict[str, Any]] = Field(default_factory=dict, sa_column=Column(JSON, nullable=False))
    """步骤 -> 该步骤用到的设置值 (脱敏, 键为展平的叶子路径)."""


class FacetDedupStatus(StrEnum):
    PENDING = "pending"
    MERGED = "merged"
    """人工确认合并."""
    REJECTED = "rejected"
    """人工判定不是同一个."""
    AUTO_MERGED = "auto_merged"
    UNDONE = "undone"
    RENAMED = "renamed"
    """用户手动改过演员展示名的记录 (``source=manual``): 不进审核页, 只让 sougouwiki 之后不再改动这个展示名."""
    WITHDRAWN = "withdrawn"  # (fork)
    """重审按现行规则撤回的待审 (``reviews.rejudge``): 不删行, 理由写在 ``reason``; 不算「用户判过不是同一个」, 之后查重仍可再提出."""


class FacetDedupSource(StrEnum):
    KEY = "key"
    """比对键相同, 确定性合并."""
    RULE = "rule"
    """规则候选 (括号拆分、前后缀), 没有大模型判定."""
    LLM = "llm"
    SOUGOUWIKI = "sougouwiki"
    """演员刮削 / 存量核对时, sougouwiki 页面标题里同一人的其它艺名与最新艺名."""
    MANUAL = "manual"
    """用户的手动操作留下的记录: 改演员展示名 (``renamed``); (fork) 人工确认、没有待审项的合并 (``merged``, ``POST /facet-dedup-reviews/manual-merge``)."""
    UNMASK = "unmask"
    """打码写法 (●○ 等) 与库里完整写法通配一致 (``facet_dedup.mask_candidates``)."""
    SITE_ID = "site_id"
    """演员库里两条实体的资料站 id 一致 (Q185, ``ACTOR_DUP_MERGE``): 强证据自动合并 (``auto_merged``), 弱证据 / 有矛盾的记待审."""
    CAST_NAME = "cast_name"
    """演员刮削时, 库里这位演员影片的网上出演名单写的是站点页面上的名字、而这个名字是库里另一位演员: 只记待审, 不自动合并
    (名字相近的不自动合并; 合并时用现艺名, 旧署名存为别名)."""
    LLM_UNDECIDED = "llm_undecided"  # (fork)
    """系列候选问过大模型 (主批 + 补送) 仍没有结论、或大模型判不同但把握不足: 进审核页等人看, 但不挡落盘 (``unresolved._pending_facet_reviews``)."""
    AUTO_DISTINCT = "auto_distinct"  # (fork)
    """程序判定「不是同一个」的记录 (系列: 两边各有 DMM 系列编号且互不相同, 或大模型明确判不同), 状态记 ``rejected``.
    不是用户的驳回: 不算进 ``list_facet_dedup_declined`` (不改变用户驳回的语义), 每轮查重重新核对依据, 依据没了就撤回 (``withdrawn``) 再重新判."""


class ActorMergeFilm(SQLModel, table=True):
    """(fork, Q494) 哪条审核记录的 ``affected.changes`` 改写过哪部片: ``facet_dedup_reviews`` 的派生反查表, 由数据库触发器维护, 程序只读."""

    __tablename__ = "actor_merge_films"  # type: ignore[assignment]

    metadata_id: int = Field(primary_key=True)
    review_id: int = Field(primary_key=True, index=True)


class FacetDedupReview(SQLModel, table=True):
    """分类重名查重发现的一组「写法不同的同一个实体」; 自动合并与待人工确认的都在这里留一行."""

    __tablename__ = "facet_dedup_reviews"  # type: ignore[assignment]

    id: int | None = Field(default=None, primary_key=True)
    kind: FacetKind = Field(index=True)
    names: list[str] = Field(default_factory=list, sa_column=Column(JSON, nullable=False))
    counts: dict[str, int] = Field(default_factory=dict, sa_column=Column(JSON, nullable=False))
    """名字 → 提出时的影片数快照."""
    suggested_canonical: str | None = None
    confidence: float | None = None
    reason: str = ""
    source: FacetDedupSource
    status: FacetDedupStatus = Field(index=True)
    decided_canonical: str | None = None
    """实际合并成的标准名; 待审与已驳回为 None."""
    affected: dict[str, Any] = Field(default_factory=dict, sa_column=Column(JSON, nullable=False))
    """合并时被改写的影片与旧值 / 新值, 以及写下的别名来源, 供撤销; 形状见 ``db/repo_types.py::MergeRecord``."""
    created_at: datetime = Field(default_factory=_utcnow)
    decided_at: datetime | None = None
    operator: str | None = None  # (fork) 经接口写入或改动它的操作者, 见 ``db/operator_stamp.py``


class UnresolvedKind(StrEnum):
    """落盘前确认的未决项类别 (``aggregate/unresolved.py``): 每类对应一张审核表里的待审行; 整理时有任一类未决就暂不落盘."""

    NFO_FIELD = "nfo_field"
    """旧 NFO 导入的字段冲突待审 (``nfo_field_reviews``)."""
    ACTOR_FIELD = "actor_field"
    """这部片的演员有字段取值待审 (``actor_field_reviews``, 冲突与疑似错人; 不含 ``actor_unverified``); 只是提示, 不挡落盘 (整理不写演员字段, ``handlers/unresolved.py::NEVER_GATING_KINDS``)."""
    ACTOR_UNVERIFIED = "actor_unverified"
    """演员的站点结果因页面主名不是这个演员、没有作品证据而没有采用 (整条不用, 只在 ``raw`` 留快照), 身份未核实 (``actor_field_reviews`` 里 ``kind=unverified``); 只是提示, 不挡落盘 (``handlers/unresolved.py::NEVER_GATING_KINDS``)."""
    ACTOR_UNSCRAPED = "actor_unscraped"
    """这部片挂的演员还没刮削过演员资料 (没有站点快照, 也没有完成的演员刮削任务)."""
    FACET_DEDUP = "facet_dedup"
    """演员 / 片商 / 发行商 / 系列 / 导演的写法查重待审 (``facet_dedup_reviews``)."""
    TAG_DEDUP = "tag_dedup"
    """标签的写法查重待审 (``facet_dedup_reviews`` 里 ``kind=tag``)."""
    ACTOR_DUP = "actor_dup"
    """演员库里两条实体疑似同一人 (``facet_dedup_reviews`` 里 ``source=site_id`` 的待审)."""
    UNMASK = "unmask"
    """打码 (和谐) 字词还原有待审处 (``unmask_records``)."""
    COSTAR = "costar"
    """共演提示待审 (``costar_records``)."""
    IMAGE = "image"
    """封面待审 (``image_reviews``)."""


class ImageReviewKind(StrEnum):
    COVER_MISMATCH = "cover_mismatch"
    """各站封面差别太大: 主选封面与别的站的封面都对不上, 多半是别的片的图."""
    LOW_RESOLUTION = "low_resolution"
    """主选封面分辨率过低."""
    LOCAL_DIFFERS = "local_differs"
    """已有本地图片与新图差别很大, 而「保留已有图片」关着: 整理会换掉它."""


class ImageReviewStatus(StrEnum):
    PENDING = "pending"
    PROCESSING = "processing"
    """已被认领、正在写影片数据 (选定封面): 仍然挡落盘, 写完才结案, 写失败退回待审."""
    RESOLVED = "resolved"


class ImageReviewResolution(StrEnum):
    CHOSEN = "chosen"
    """用户选了一张作封面 (封面字段随之锁定)."""
    KEPT = "kept"
    """用户选「保持现状」."""
    KEEP_LOCAL = "keep_local"
    """「与已有图片不同」: 用户选保留本地图; 整理这部片时按「保留已有图片」处理 (不替换本地图)."""
    SUPERSEDED = "superseded"
    """同一部片在别的待审上选定了封面, 这条随之结案 (原因见 ``note``)."""
    CLEARED = "cleared"
    """重刮后不再有这个问题, 自动结案."""


class ImageReview(SQLModel, table=True):
    """封面待审: 每部片每种问题至多一行; 重刮时按当时的结果刷新 (用户已处理且候选没变的不重开)."""

    __tablename__ = "image_reviews"  # type: ignore[assignment]
    __table_args__ = (UniqueConstraint("metadata_id", "kind", name="uq_image_reviews_metadata_kind"),)

    id: int | None = Field(default=None, primary_key=True)
    metadata_id: int = Field(foreign_key="metadata.id", index=True, ondelete="CASCADE")
    kind: ImageReviewKind
    status: ImageReviewStatus = Field(index=True)
    resolution: ImageReviewResolution | None = None
    candidates: list[dict[str, Any]] = Field(default_factory=list, sa_column=Column(JSON, nullable=False))
    """候选封面: ``{url, site, role (primary / other / local), width, height, distance}``; ``local`` 是本地已有的图 (url 为路径)."""
    fingerprint: str = ""
    """候选网址集合的摘要; 重刮得到同一集合且用户已处理时不重开."""
    reason: str = ""
    chosen_url: str | None = None
    note: str = ""
    """结案原因 (自动结案、随别的待审结案时写明)."""
    superseded_by: int | None = None
    """随哪一条待审的选图一起结案的 (那条的 id); 只用于选图写失败时精确退回这一批."""
    created_at: datetime = Field(default_factory=_utcnow)
    updated_at: datetime = Field(default_factory=_utcnow)
    resolved_at: datetime | None = None
    operator: str | None = None  # (fork) 经接口写入或改动它的操作者, 见 ``db/operator_stamp.py``


class OrganizeGateOverride(SQLModel, table=True):
    """落盘前确认: 人工放行一部片 (不管它当时有哪些未决项, 先整理). 每部片至多一行.

    ``snapshot`` 是放行那一刻的未决项 (``[kind, ref_id, subject]`` 列表); 之后当前未决项全都在快照里才继续放行,
    出现快照里没有的新未决项就照样挡下 (再放行一次会换成新的快照)."""

    __tablename__ = "organize_gate_overrides"  # type: ignore[assignment]

    id: int | None = Field(default=None, primary_key=True)
    metadata_id: int = Field(foreign_key="metadata.id", unique=True, ondelete="CASCADE")
    snapshot: list[list[Any]] = Field(default_factory=list, sa_column=Column(JSON, nullable=False))
    note: str = ""
    created_at: datetime = Field(default_factory=_utcnow)


class AgentSessionStatus(StrEnum):
    ACTIVE = "active"
    AWAITING_APPROVAL = "awaiting_approval"
    CLOSED = "closed"


class SavedQueryEntity(StrEnum):
    """交付目标, 决定 Browse 深链与主键语义."""

    METADATA = "metadata"
    ACTOR = "actor"
    DATA = "data"


DEFAULT_SESSION_TITLE = "新会话"
"""会话标题默认值; 建表、创建请求与标题生成失败的回退共用."""


class AgentSession(SQLModel, table=True):
    """会话索引; 完整 trace 落盘, 不在本表."""

    __tablename__ = "agent_sessions"  # type: ignore[assignment]

    id: int | None = Field(default=None, primary_key=True)
    title: str = Field(default=DEFAULT_SESSION_TITLE, nullable=False)
    status: AgentSessionStatus = Field(default=AgentSessionStatus.ACTIVE, index=True)
    created_at: datetime = Field(default_factory=_utcnow)
    updated_at: datetime = Field(default_factory=_utcnow)


class SavedQuery(SQLModel, table=True):
    """查询预设; 权威为 SQL, 结果仅内存缓存."""

    __tablename__ = "saved_queries"  # type: ignore[assignment]

    id: int | None = Field(default=None, primary_key=True)
    name: str = Field(nullable=False)
    description: str = Field(default="", nullable=False)
    sql: str = Field(nullable=False)
    entity: SavedQueryEntity = Field(index=True)
    session_id: int | None = Field(default=None, foreign_key="agent_sessions.id", index=True)
    persisted: bool = Field(default=False, index=True)
    created_at: datetime = Field(default_factory=_utcnow)
    updated_at: datetime = Field(default_factory=_utcnow)


# --- 系列补全 ---


class SeriesWorkStatus(StrEnum):
    """清单作品相对本地库的状态; 读取时按番号现算, 不落库."""

    OWNED = "owned"
    """有 Metadata 且至少关联一个 MediaFile."""
    METADATA_ONLY = "metadata_only"
    """有 Metadata 但没有 MediaFile."""
    MISSING = "missing"
    """本地没有这个番号的 Metadata."""


class SeriesWorkKind(StrEnum):
    """清单作品的种类 (落库). 非正片默认在系列页与缺片统计里隐藏; 影片自己的系列字段不受影响."""

    ORIGINAL = "original"
    """正片."""
    SPLIT = "split"
    """分割版: 把一部原片拆成几部另发, 内容与原片相同."""
    COMPILATION = "compilation"
    """合集 / 总集编 / 精选."""
    REISSUE = "reissue"
    """重发: 同内容换新番号再发 (AI 重制、低价版)."""
    EDITION = "edition"
    """版本: 同一作品的限定版、租赁版、蓝光版 (TK / DK / R 前缀, DOD / BOD 后缀等)."""


class SeriesKindSource(StrEnum):
    RULE = "rule"
    LLM = "llm"
    MANUAL = "manual"
    """用户手改; 自动分类不覆盖."""
    COMPILATION = "compilation"
    """(fork) 合集识别; 自动分类里优先于规则与大模型, 不盖过人工."""


class SeriesCatalog(SQLModel, table=True):
    """一个 DMM 系列的作品清单; 按 DMM 系列 ID 唯一, 与本地 ``Series`` 实体经 ``SeriesCatalogLink`` 关联."""

    __tablename__ = "series_catalogs"  # type: ignore[assignment]

    id: int | None = Field(default=None, primary_key=True)
    dmm_series_id: str = Field(unique=True, nullable=False)
    name: str = Field(nullable=False)
    """日文系列名."""
    refreshed_at: datetime | None = None
    """最近一次刷新的时间, 成败都记."""
    refresh_error: str | None = None
    """最近一次刷新的错误; 成功则清空."""
    initialized: bool = Field(default=False, nullable=False)
    """首次刷新已完成. 之后新出现的作品才标 ``is_new``."""
    subscribed_at: datetime | None = None
    """订阅时间; 有值表示已订阅, 订阅的清单随每周刷新检查新片."""
    shown_formats: list[str] | None = Field(default=None, sa_column=Column(JSON, nullable=True))
    """(fork) 用户为这个清单选的画面形态 (``crawlers/series_facets.py``: 2d / vr); 空为没选过, 显示部数多的一种."""
    shown_sources: list[str] | None = Field(default=None, sa_column=Column(JSON, nullable=True))
    """(fork) 用户为这个清单选的来源网站 (dmm / mgstage); 空为没选过, 显示部数多的一个."""
    mgstage_series: str | None = None
    """(fork) 同一系列在 MGStage 的检索键 (``series[]`` 参数值); 空为还没找到. 找法见 ``handlers/series_mgstage.py``."""
    mgstage_initialized: bool = Field(default=False, nullable=False, sa_column_kwargs={"server_default": "0"})
    """(fork) MGStage 一览已并入过一次; 之后 MGStage 新出现的作品才标 ``is_new``."""
    created_at: datetime = Field(default_factory=_utcnow)


class SeriesCatalogLink(SQLModel, table=True):
    """本地 ``Series`` 实体与清单的关联; 每个实体一行. ``catalog_id`` 为空表示解析不出 DMM 系列 ID, ``error`` 记原因."""

    __tablename__ = "series_catalog_links"  # type: ignore[assignment]

    series_id: int = Field(foreign_key="series.id", primary_key=True, ondelete="CASCADE")
    catalog_id: int | None = Field(default=None, foreign_key="series_catalogs.id", index=True, ondelete="CASCADE")
    error: str | None = None
    checked_at: datetime = Field(default_factory=_utcnow)
    foreign_basis: str | None = None
    """(fork) 「疑为联动作品」结论依据的规则版本与来源快照指纹; 依据变了就重判."""


class SeriesCatalogWork(SQLModel, table=True):
    """清单里的一部作品. 刷新只增不删; 来源不再给出的作品保留并标 ``in_source = False``."""

    __tablename__ = "series_catalog_works"  # type: ignore[assignment]
    __table_args__ = (UniqueConstraint("catalog_id", "number", name="uq_series_catalog_works_number"),)

    id: int | None = Field(default=None, primary_key=True)
    catalog_id: int = Field(foreign_key="series_catalogs.id", index=True, ondelete="CASCADE")
    number: str = Field(nullable=False, index=True)
    content_id: str | None = None
    title: str | None = None
    release: str | None = None
    """DMM 一览给的日期 (配信柜台是配信开始日)."""
    official_release: str | None = None
    """(fork) 官方资料库的实体发售日 (``crawlers/series_facts.py``)."""
    cover_url: str | None = None
    actors: list[str] = Field(default_factory=list, sa_column=Column(JSON))
    first_seen_at: datetime = Field(default_factory=_utcnow)
    is_new: bool = Field(default=False, nullable=False)
    in_source: bool = Field(default=True, nullable=False)
    listed_on: dict[str, bool] = Field(
        default_factory=dict, sa_column=Column(JSON, nullable=False, server_default="{}")
    )
    """(fork) 出现过这部作品的网站系列一览 (dmm / mgstage) -> 现在是否仍列出; ``in_source`` 是其中有一个仍列出."""
    kind: SeriesWorkKind = Field(
        default=SeriesWorkKind.ORIGINAL, nullable=False, sa_column_kwargs={"server_default": "ORIGINAL"}
    )
    """作品种类; 非 ``original`` 在系列页与缺片统计里默认隐藏 (``handlers/series_classify.py``)."""
    kind_source: SeriesKindSource | None = None
    kind_reason: str | None = None
    kind_of: str | None = None
    """原片番号 (找得到时): 分割版 / 重发 / 版本指向的那一部."""
    kind_version: int = Field(default=0, nullable=False, sa_column_kwargs={"server_default": "0"})
    """分类时的规则版本; 低于当前版本的作品在下次分类时重判. 0 为还没判过."""
    llm_answer: dict[str, Any] | None = Field(default=None, sa_column=Column(JSON(none_as_null=True), nullable=True))
    """(fork) 被合集结论盖掉的大模型原答案 (kind / kind_of / kind_reason / kind_version); 只在来源为 ``compilation`` 时有值."""
    runtime_mins: int | None = None
    """r18dev 的片长 (分钟); DMM 系列接口不带."""
    category_ids: list[int] = Field(default_factory=list, sa_column=Column(JSON))
    """r18dev 分类里与种类判定有关的那几个 (ベスト・総集編、4 时间以上)."""
    traits_checked: bool = Field(default=False, nullable=False, sa_column_kwargs={"server_default": "0"})
    """已按 content_id 去 r18dev 取过片长与分类 (取不到也记已取, 镜像换了再重取靠规则版本)."""


def _sync_match_key(
    _mapper: Mapper[Any],
    _connection: Connection,
    target: Actor | ActorAlias | Director | Tag | Studio | Publisher | Series,
) -> None:
    target.match_key = compute_match_key(target.name)


def _sync_overview_hash(_mapper: Mapper[Any], _connection: Connection, target: Actor) -> None:
    target.overview_hash = overview_source_hash(target.overview)


event.listen(Actor, "before_insert", _sync_overview_hash)
event.listen(Actor, "before_update", _sync_overview_hash)

# 比对键随名字写入 / 改名自动维护: 所有经 ORM 的创建与改名路径 (含批量 ``add_all``) 都不必各自记得写它.
for _keyed in (Actor, ActorAlias, Director, Tag, Studio, Publisher, Series):
    event.listen(_keyed, "before_insert", _sync_match_key)
    event.listen(_keyed, "before_update", _sync_match_key)


# 第二层写库守卫: Metadata 值列的改动必须有 ``lineage_write`` 范围 (见 ``amane.lineage.guard``).
from amane.lineage.guard import install as _install_lineage_guard  # noqa: E402

_install_lineage_guard()

# (fork) 落库时记操作者 (见 ``amane.db.operator_stamp``).
from amane.db.operator_stamp import install as _install_operator_stamp  # noqa: E402

_install_operator_stamp()

# (fork) 变性/伪娘类演员标记的判定结果表: 模型在独立文件, 这里只登记到同一份 metadata.
# (fork) JavLibrary 状态同步的账本与想要清单表: 模型在独立文件, 这里只登记到同一份 metadata.
# (fork) 论坛下载的三张表 (帖子、链接、追踪): 同上.
from . import actor_trust_models as _actor_trust_models  # noqa: E402, F401
from . import birthday_placeholder_models as _birthday_placeholder_models  # noqa: E402, F401  (fork)
from . import budget_retry_models as _budget_retry_models  # noqa: E402, F401  (fork)
from . import cloud115_models as _cloud115_models  # noqa: E402, F401  (fork) 115 网盘整理
from . import compilation_models as _compilation_models  # noqa: E402, F401  (fork) 合集识别
from . import download_models as _download_models  # noqa: E402, F401  (fork)
from . import forum_models as _forum_models  # noqa: E402, F401
from . import javlibrary_sync_models as _javlibrary_sync_models  # noqa: E402, F401
from . import localized_name_models as _localized_name_models  # noqa: E402, F401  (fork)
from . import locked_skip_models as _locked_skip_models  # noqa: E402, F401  (fork) 因锁跳过
from . import online_check_models as _online_check_models  # noqa: E402, F401  (fork)
from . import operation_log_models as _operation_log_models  # noqa: E402, F401  (fork)
from . import performer_flag_models as _performer_flag_models  # noqa: E402, F401
from . import pinned_url_models as _pinned_url_models  # noqa: E402, F401
from . import release_version_models as _release_version_models  # noqa: E402, F401  (fork)
from . import rescue_failure_models as _rescue_failure_models  # noqa: E402, F401
from . import review_rejudge_models as _review_rejudge_models  # noqa: E402, F401
from . import source_gap_models as _source_gap_models  # noqa: E402, F401  (fork)
from . import transcode_models as _transcode_models  # noqa: E402, F401  (fork) 视频转码
from . import ui_session_models as _ui_session_models  # noqa: E402, F401  (fork)
from . import undo_models as _undo_models  # noqa: E402, F401  (fork) 撤销记录
from . import unmask_word_models as _unmask_word_models  # noqa: E402, F401  (fork)
