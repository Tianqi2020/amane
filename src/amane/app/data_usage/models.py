"""数据管理的条目模型与分类策略. 条目的名称与后果说明由前端按 ``type`` 翻译, 后端只给代码."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from enum import StrEnum

from pydantic import BaseModel, Field


class DataUsageLevel(StrEnum):
    SAFE = "safe"
    """放心清: 只是运行产生的副本或历史记录."""
    REDOWNLOAD = "redownload"
    """清了需要时会重新下载、重算或重建."""
    LOSSY = "lossy"
    """清了会丢东西, 可能找不回 (上游下架、模型不同): 界面清除前要用户明确确认."""
    PROTECTED = "protected"
    """只显示, 不可清."""


class DataUsageType(StrEnum):
    DATABASE = "database"
    DATABASE_BACKUP = "database_backup"
    CONFIG = "config"
    IMAGE_CACHE = "image_cache"
    TRAILER_CACHE = "trailer_cache"
    UNREFERENCED_RESOURCES = "unreferenced_resources"
    UNTRACKED_RESOURCES = "untracked_resources"
    ARCHIVE = "archive"
    UNDO_RECORDS = "undo_records"  # (fork)
    DISCARDED_DATA = "discarded_data"
    RAW_PAGES = "raw_pages"
    SOURCES = "sources"
    TRANSLATION_CACHE = "translation_cache"
    SEMANTIC_INDEX = "semantic_index"
    SEMANTIC_MODELS = "semantic_models"
    SR_TOOLS = "sr_tools"
    SR_POSTERS = "sr_posters"
    SERIES_CATALOG_CACHE = "series_catalog_cache"
    GFRIENDS_INDEX = "gfriends_index"
    AGENT_SESSIONS = "agent_sessions"
    PLUGINS = "plugins"
    TEST_MODE = "test_mode"
    WATERMARKS = "watermarks"
    OTHER_DATA = "other_data"
    APP_LOGS = "app_logs"
    TASK_LOGS = "task_logs"
    LIBRARY_TRASH = "library_trash"
    LIBRARY_UNDO = "library_undo"


class DataUsagePart(StrEnum):
    """(fork) 分开统计的四块: 界面各取各的, 先算好的先显示."""

    SMALL = "small"
    """数据目录里除下面几项以外的所有条目, 加上应用日志."""
    SERIES_CATALOG = "series_catalog"
    RESOURCES = "resources"
    """``resources`` 目录与数据库记录对账得出的条目."""
    TASK_LOGS = "task_logs"


@dataclass(frozen=True)
class TypePolicy:
    level: DataUsageLevel
    needs_idle_worker: bool = False
    """清除会动 worker 可能正在用的东西 (资源文件、工具二进制、模型): 须没有任务在执行."""


POLICIES: dict[DataUsageType, TypePolicy] = {
    DataUsageType.DATABASE: TypePolicy(DataUsageLevel.PROTECTED),
    DataUsageType.CONFIG: TypePolicy(DataUsageLevel.PROTECTED),
    DataUsageType.PLUGINS: TypePolicy(DataUsageLevel.PROTECTED),
    DataUsageType.TEST_MODE: TypePolicy(DataUsageLevel.PROTECTED),
    DataUsageType.WATERMARKS: TypePolicy(DataUsageLevel.PROTECTED),
    DataUsageType.OTHER_DATA: TypePolicy(DataUsageLevel.PROTECTED),
    DataUsageType.UNTRACKED_RESOURCES: TypePolicy(DataUsageLevel.PROTECTED),
    DataUsageType.ARCHIVE: TypePolicy(DataUsageLevel.PROTECTED),
    # (fork) 弃置片的数据只经「删除弃置片的数据」接口 (只删弃置片的数据库数据和这个文件夹里它的文件) 清除
    DataUsageType.DISCARDED_DATA: TypePolicy(DataUsageLevel.PROTECTED),
    DataUsageType.RAW_PAGES: TypePolicy(DataUsageLevel.PROTECTED),
    DataUsageType.SOURCES: TypePolicy(DataUsageLevel.PROTECTED),
    DataUsageType.LIBRARY_UNDO: TypePolicy(DataUsageLevel.PROTECTED),
    DataUsageType.DATABASE_BACKUP: TypePolicy(DataUsageLevel.SAFE),
    DataUsageType.UNREFERENCED_RESOURCES: TypePolicy(DataUsageLevel.SAFE, needs_idle_worker=True),
    DataUsageType.APP_LOGS: TypePolicy(DataUsageLevel.SAFE),
    DataUsageType.TASK_LOGS: TypePolicy(DataUsageLevel.SAFE),
    DataUsageType.SEMANTIC_INDEX: TypePolicy(DataUsageLevel.REDOWNLOAD),
    DataUsageType.SEMANTIC_MODELS: TypePolicy(DataUsageLevel.REDOWNLOAD, needs_idle_worker=True),
    DataUsageType.SR_TOOLS: TypePolicy(DataUsageLevel.REDOWNLOAD, needs_idle_worker=True),
    DataUsageType.SR_POSTERS: TypePolicy(DataUsageLevel.REDOWNLOAD, needs_idle_worker=True),
    DataUsageType.GFRIENDS_INDEX: TypePolicy(DataUsageLevel.REDOWNLOAD),
    # 图片和预告片: 上游已下架的片下不回来; 译文: 换了模型可能复现不出同样的译文. 都按「可能找不回」处理.
    DataUsageType.IMAGE_CACHE: TypePolicy(DataUsageLevel.LOSSY, needs_idle_worker=True),
    DataUsageType.TRAILER_CACHE: TypePolicy(DataUsageLevel.LOSSY, needs_idle_worker=True),
    # 系列补全页缺片的封面与剧照: 清了下次刷新清单时重下, 已下架的下不回来.
    DataUsageType.SERIES_CATALOG_CACHE: TypePolicy(DataUsageLevel.LOSSY, needs_idle_worker=True),
    DataUsageType.TRANSLATION_CACHE: TypePolicy(DataUsageLevel.LOSSY),
    DataUsageType.AGENT_SESSIONS: TypePolicy(DataUsageLevel.LOSSY),
    DataUsageType.UNDO_RECORDS: TypePolicy(DataUsageLevel.LOSSY),  # (fork) 清了就恢复不了
    DataUsageType.LIBRARY_TRASH: TypePolicy(DataUsageLevel.LOSSY),
}

DATA_LOCATION = "data_dir"
LOG_LOCATION = "log_dir"
LIBRARY_LOCATION_PREFIX = "library:"

DATA_TYPES = frozenset(
    {
        DataUsageType.DATABASE,
        DataUsageType.DATABASE_BACKUP,
        DataUsageType.CONFIG,
        DataUsageType.IMAGE_CACHE,
        DataUsageType.TRAILER_CACHE,
        DataUsageType.UNREFERENCED_RESOURCES,
        DataUsageType.UNTRACKED_RESOURCES,
        DataUsageType.ARCHIVE,
        DataUsageType.UNDO_RECORDS,
        DataUsageType.DISCARDED_DATA,
        DataUsageType.RAW_PAGES,
        DataUsageType.SOURCES,
        DataUsageType.TRANSLATION_CACHE,
        DataUsageType.SEMANTIC_INDEX,
        DataUsageType.SEMANTIC_MODELS,
        DataUsageType.SR_TOOLS,
        DataUsageType.SR_POSTERS,
        DataUsageType.SERIES_CATALOG_CACHE,
        DataUsageType.GFRIENDS_INDEX,
        DataUsageType.AGENT_SESSIONS,
        DataUsageType.PLUGINS,
        DataUsageType.TEST_MODE,
        DataUsageType.WATERMARKS,
        DataUsageType.OTHER_DATA,
    }
)
LOG_TYPES = frozenset({DataUsageType.APP_LOGS, DataUsageType.TASK_LOGS})
LIBRARY_TYPES = frozenset({DataUsageType.LIBRARY_TRASH, DataUsageType.LIBRARY_UNDO})


def library_location(library_id: int) -> str:
    return f"{LIBRARY_LOCATION_PREFIX}{library_id}"


def item_key(location: str, kind: DataUsageType) -> str:
    return f"{location}/{kind.value}"


class TrashSeenEntry(BaseModel):
    """(fork) 回收目录顶层的一项, 统计那一刻的样子."""

    name: str
    size_bytes: int
    file_count: int
    stamp: str = ""
    """文件号与修改时间拼成的指纹 (字符串: 前端的数字装不下); 为空表示无法核对, 这一项不清."""


class UndoWatermark(BaseModel):
    """(fork) 统计那一刻最新的撤销记录: 之后新增的不清."""

    through_id: int
    through_at: datetime | None = None
    """没有记录时为空: 什么都不清."""


SEEN_THROUGH_TYPES = frozenset(
    {
        DataUsageType.AGENT_SESSIONS,
        DataUsageType.IMAGE_CACHE,
        DataUsageType.TRAILER_CACHE,
        DataUsageType.SERIES_CATALOG_CACHE,
    }
)
"""(fork, Q510) 清除请求要带统计开始时刻的类型."""


class DataSnapshot(BaseModel):
    """(fork) 用户在统计里看到的内容. 清库回收目录与撤销记录时原样带回, 只清它列出的."""

    trash_entries: list[TrashSeenEntry] | None = None
    undo: UndoWatermark | None = None
    through: datetime | None = None
    """(fork, Q510) 统计开始的时刻: 助理会话、图片 / 预告片 / 系列补全缓存只清此前就有的, 统计之后新增的不清."""
    resources_through_id: int | None = None
    """(fork, Q510) 统计开始时资源表最大的行号: 图片 / 预告片缓存只清不大于它的行."""


class DataUsageItem(BaseModel):
    key: str
    """稳定标识 ``{位置}/{类型}``, 清除接口按它指认条目."""
    location: str
    """``data_dir`` / ``log_dir`` / ``library:{id}``."""
    location_label: str
    type: DataUsageType
    path: str
    """展示用; 一个条目可能由同目录下的若干文件组成, 此处给目录或主文件."""
    size_bytes: int
    file_count: int
    level: DataUsageLevel
    clearable: bool
    """协议级可清: 级别不是 ``protected`` 且没有扫描错误."""
    needs_idle_worker: bool = False
    error: str | None = None
    """该条扫描失败 (媒体库不可达、超时等) 的原因; 不影响其它条目."""
    snapshot: DataSnapshot | None = Field(default=None, exclude_if=lambda value: value is None)
    """(fork) 库回收目录与撤销记录才有: 清除请求要带回."""


class DataUsageLocation(BaseModel):
    location: str
    label: str
    path: str
    total_bytes: int
    free_bytes: int | None = None
    """所在磁盘剩余空间; 读不到时为空."""
    error: str | None = None


class DataUsageResponse(BaseModel):
    items: list[DataUsageItem]
    locations: list[DataUsageLocation]
    libraries_included: bool
    """本次是否扫描了媒体库 (``include_libraries``)."""
    running_tasks: int
    """此刻正在执行的任务数; 非零时需要 worker 空闲的条目不可清."""
    item_order: list[str] | None = Field(default=None, exclude_if=lambda value: value is None)
    """(fork) 只有 ``part=small`` 给: 数据目录顶层条目 (含系列目录缓存) 在不分块结果里的先后, 合并各块时按它排."""
    measured_at: datetime | None = Field(default=None, exclude_if=lambda value: value is None)
    """(fork) 只有给的是上一次的结果 (``previous=true``) 时有: 那次统计的时间. 这时各条目一律不可清."""


class DataClearRequest(BaseModel):
    keys: list[str]
    confirm_lossy: bool = False
    """含「清除后可能找不回」(``lossy``) 的条目时必须为真; 界面在用户勾选确认后传, 代理工具调接口同样受这条约束."""
    snapshots: dict[str, DataSnapshot] = Field(default_factory=dict)
    """(fork) 条目 key -> 统计结果里那一条的 ``snapshot``. 库回收目录与撤销记录必须带, 之后新增或变过的不清."""


class DataClearStatus(StrEnum):
    CLEARED = "cleared"
    PARTIAL = "partial"
    FAILED = "failed"
    NOTHING = "nothing"
    """范围内已经没有东西可清."""
    STARTED = "started"
    """(fork) 已交给后台执行 (数据库备份), 结果见备份清理状态接口."""


class DataClearResult(BaseModel):
    key: str
    status: DataClearStatus
    freed_bytes: int = 0
    removed: int = 0
    """删除的文件 / 记录 / 条目数, 口径随条目类型而异."""
    moved_to_undo: bool = False
    """测试模式开启: 内容挪进了 ``.amane_undo`` 而不是真删, 没有释放空间."""
    error: str | None = None


class DataClearResponse(BaseModel):
    results: list[DataClearResult]
    freed_bytes: int


class DataUsageRefusal(Exception):
    """清除请求本身不合规 (未知条目、不可清条目): 对应 422."""


class DataUsageBusy(Exception):
    """有任务在执行, 暂不能清除需要 worker 空闲的条目: 对应 409."""
