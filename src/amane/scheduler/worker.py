"""每个任务在独立 contextvars 中执行; Recorder 安装 task.log FileHandler 与结构化产物."""

import asyncio
import time
from contextlib import suppress
from typing import TYPE_CHECKING, Any

import structlog
from pydantic import BaseModel

from .. import failures, nfo_changes, operator_context, task_issues, task_outcome  # (fork)
from ..concurrency.net_activity import NetActivity, bind_activity  # (fork) 请求全在排队就让位
from ..concurrency.priority import bind_task_priority  # (fork) 限速门前按任务优先级排队
from ..concurrency.slot_lease import SlotLease  # (fork) 工作位软让位
from ..config import HotSettings
from ..crawlers.actor import actor_registry  # (fork)
from ..db import raw_archive  # (fork)
from ..db.models import RESULT_ERROR_KIND_KEY, RESULT_REDO_KEY, TASK_CANCEL_ERROR, TaskType
from ..db.task_group_context import current_group_id
from ..error_text import DETAIL_KEY as ERROR_DETAIL_KEY  # (fork)
from ..error_text import describe  # (fork)
from ..events import EventType, TaskGroupUpdateThrottle
from ..handlers.protocol import RetryPlan, TaskResult
from ..llm.availability import translation_gate  # (fork)
from ..observability import Recorder
from ..secret_scrub import scrub_text
from ..task_warnings import TaskWarning  # (fork)
from ..transient import NETWORK_RETRY_TYPES, RETRY_DELAYS_S, network_reason, transient_reason  # (fork)
from ..transient import RESULT_KEY as TRANSIENT_KEY
from .claim_gate import ClaimGate  # (fork)
from .offline_lane import OfflineLane, is_offline_scrape  # (fork)
from .post_batch_dedup import chain_after  # (fork)
from .site_hold import BROWSER_PAUSED_HOLD_S, SiteHolds, holds_from_result, merge_blocked
from .slot_park import ParkRegistry
from .translation_hold import TranslationHold  # (fork)

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable, Collection, Iterable, Mapping, Sequence
    from pathlib import Path

    from ..db.models import Task
    from ..db.repository import Repository
    from ..events import EventBus
    from ..handlers.protocol import TaskHandler

DEFAULT_TYPE_CONCURRENCY: dict[TaskType, int] = {
    TaskType.ACTOR_OVERVIEW_TRANSLATE: 1,
    TaskType.FACET_NAMES_SYNC: 1,
    TaskType.ACTOR_DUP_MERGE: 1,
    TaskType.GENRE_CANONICALIZE: 1,
    TaskType.PERFORMER_FLAG_SYNC: 1,  # (fork)
    TaskType.PERFORMER_FLAG_RECOMPUTE: 1,  # (fork)
    TaskType.JAVLIBRARY_SYNC: 1,  # (fork)
    TaskType.COMPILATION_SYNC: 1,  # (fork)
    TaskType.JAVLIBRARY_WANT: 1,  # (fork) 同账号一次一部
    TaskType.FORUM_SEARCH: 1,  # (fork) 一个浏览器配置目录只能一个任务用
    TaskType.CLOUD115_SCAN: 1,  # (fork) 115 网盘一个账号一次一个请求序列
    TaskType.CLOUD115_APPLY: 1,  # (fork)
    TaskType.TRANSCODE_REPLACE: 1,  # (fork) 大文件读写, 不并发压 NAS
    TaskType.REVIEW_REJUDGE: 1,  # (fork) 冲突审核重审一次一个 (会合并演员、改审核行)
    TaskType.LINEAGE_BACKFILL: 1,  # (fork) 第二层补记一次一个
    TaskType.SOURCE_GAP_SCAN: 1,  # (fork) 离线盘点一次一个
    TaskType.SOURCES_PAGES_CHECK: 1,  # (fork) 页面原文核对一次一个 (只读)
    TaskType.OUTPUTS_STALE_CHECK: 1,  # (fork) NFO 过期检查一次一个 (只读, 不与整理互斥)
    TaskType.RECOMPUTE: 1,  # (fork) 离线重算一次一个 (只读主库与来源库, 全库跑时占一个位很久)
    TaskType.NAME_LOCALIZE: 1,  # (fork) 名称中文版生成一次一个 (机翻占本机模型)
    TaskType.R18_IMPORT: 1,  # (fork) 换库一次一个
    TaskType.R18_ROLLBACK: 1,  # (fork)
    TaskType.FILE_MARKS: 1,  # (fork) 一次一个: 写 NFO 与图片, 大批量字幕变化时不并发压 NAS
    # (fork) 演员刮削的总速度由 javdb 的账号限速决定 (每位约 2 次请求, 每小时不过 240 次): 同时跑再多也不会更快 (Q199).
    # 在限速门前排队满 3 秒的会让出工作位 (``concurrency/net_activity.py``), 让位中的不计入这个上限; 它只限同时真正在干活的个数.
    TaskType.ACTOR_SCRAPE: 4,
}
"""内置的按类型并发上限 (演员简介翻译、片商 / 厂牌名同步、标签收敛一次一个, 演员刮削 4 个); 用户在 ``worker.type_concurrency`` 里列出同一类型则以用户为准."""

FAIR_SHARE_BASE_PRIORITY = 0
"""公平分配工作位时, 优先级高于它的排队任务 (交互 / 管理任务) 不参与轮转, 照旧最先取; 批量任务 (0 及以下) 才按类型保底."""

MUTUALLY_EXCLUSIVE_TYPES: tuple[frozenset[TaskType], ...] = (
    frozenset(
        {
            TaskType.FACET_NAMES_SYNC,
            TaskType.FACET_DEDUP,
            TaskType.ACTOR_DUP_MERGE,
            TaskType.REVIEW_REJUDGE,
            # (fork) 离线重算读的是「当前」分类与演员实体: 与会改名 / 并入它们的任务互斥, 免得一次运行里前后用了两套名字 (与刮削不互斥)
            TaskType.RECOMPUTE,
            # (fork) r18 换库 / 退回: 重算与片商名同步读这份库, 换库那一刻不能跨两个版本
            TaskType.R18_IMPORT,
            TaskType.R18_ROLLBACK,
        }
    ),  # (fork) 重审也会合并分类 / 演员
    # 成果清单核对要读媒体库里的文件 (NAS 上 Windows / SMB 的共享冲突会让同一时刻的改名 / 挪动失败), 与会改名、挪动库内文件的任务两两互斥.
    # 一对一对写而不并成一组: 并成一组的话, 整理与删除同时在跑会把整组 (含整理自己) 都挡住, 整理再也认领不了新任务.
    frozenset({TaskType.OUTPUTS_CHECK, TaskType.ORGANIZE}),
    frozenset({TaskType.OUTPUTS_CHECK, TaskType.DELETE}),
    frozenset({TaskType.OUTPUTS_CHECK, TaskType.DISCARD}),
    frozenset({TaskType.OUTPUTS_CHECK, TaskType.DISCARD_RESTORE}),
    frozenset({TaskType.OUTPUTS_CHECK, TaskType.LEGACY_CLEANUP}),
    frozenset({TaskType.OUTPUTS_CHECK, TaskType.TEST_MODE_UNDO}),
    # 下面这些任务也会在库里原地替换 / 清理文件 (图片放大、NFO 字段同步 / 标签修复、弃置占位 NFO、扫描无效文件、刷新里的清理).
    frozenset({TaskType.OUTPUTS_CHECK, TaskType.POSTER_UPSCALE}),
    frozenset({TaskType.OUTPUTS_CHECK, TaskType.NFO_FIELD_SYNC}),
    frozenset({TaskType.OUTPUTS_CHECK, TaskType.NFO_TAG_REPAIR}),
    frozenset({TaskType.OUTPUTS_CHECK, TaskType.DISCARD_MOVIE_NFO}),
    frozenset({TaskType.OUTPUTS_CHECK, TaskType.SCAN_INVALID}),
    frozenset({TaskType.OUTPUTS_CHECK, TaskType.REFRESH}),
    frozenset({TaskType.OUTPUTS_CHECK, TaskType.FILE_MARKS}),  # (fork) 就地改 NFO 与 poster / thumb
    frozenset({TaskType.OUTPUTS_CHECK, TaskType.TRANSCODE_REPLACE}),  # (fork) 换掉片库里的视频
    frozenset(
        {TaskType.OUTPUTS_CHECK, TaskType.SOURCES_BACKFILL}
    ),  # (fork) 回填的「读旧 NFO 文件」步骤读媒体库, 与成果核对互斥
)
"""同一组里的任务类型不同时跑: 组内有一个在跑时, 其余类型本轮不认领 (留在队列里). 前者两者都会改名 / 并入分类实体与规则; 后者见注释."""
# (fork) 回填同样读媒体库里的 NFO, 与成果核对互斥的那一串会改名 / 挪文件的任务逐对互斥 (写法同上, 以核对的那一组为准).
MUTUALLY_EXCLUSIVE_TYPES += tuple(
    frozenset({TaskType.SOURCES_BACKFILL, other})
    for group in MUTUALLY_EXCLUSIVE_TYPES
    if TaskType.OUTPUTS_CHECK in group
    for other in sorted(group - {TaskType.OUTPUTS_CHECK, TaskType.SOURCES_BACKFILL}, key=str)
)
# (fork) 同步与「加入下载」的想要写入都在 JavLibrary 账号上写: 同一时刻只跑一个 (站点把写入绑在最近打开的那一页上)
MUTUALLY_EXCLUSIVE_TYPES += (frozenset({TaskType.JAVLIBRARY_SYNC, TaskType.JAVLIBRARY_WANT}),)
# (fork) 115 网盘: 盘点写索引、整理边改网盘边改索引, 同一时刻只跑一个 (整理清单按盘点完的索引算)
MUTUALLY_EXCLUSIVE_TYPES += (frozenset({TaskType.CLOUD115_SCAN, TaskType.CLOUD115_APPLY}),)

logger = structlog.get_logger()

RETRY_MAX_WAIT_S = 2 * 3600.0
"""(fork) 要重做的网址最早也得过这么久才能再取时, 不再自动排 (留给以后重刮或用户手动重取)."""

CANCEL_ERROR = TASK_CANCEL_ERROR
SHUTDOWN_ERROR = "应用关闭, 任务被中断"
# 被中断 (优雅关停或强杀重启) 后放回队列自动重跑的类型白名单: 只收「重跑无害」的, 每个类型写明理由 (逐个核对过处理器的副作用).
# 被关停取消时保持 RUNNING, 由 ``recover_interrupted_tasks`` 放回; 不在表里的类型标 FAILED, 交人工处理.
# (fork) 整理不收: 落盘只由用户本人发起, 被中断的整理记失败并进告警栏, 不自动重排.
# 不收的类型逐个写在下面的 ``NO_REQUEUE_REASONS`` (两张表合起来须覆盖全部任务类型, ``tests/scheduler/test_requeue_coverage.py`` 核对).
REQUEUE_REASONS: dict[TaskType, str] = {
    TaskType.SCRAPE: "只读网络, 结果写库幂等",
    TaskType.ACTOR_SCRAPE: "只读网络, 结果写库幂等",
    TaskType.REFRESH: "只扫描并登记库内记录 (不整理、不改文件), 按磁盘现状重算增删; 后继 SCRAPE 与 FILE_MARKS 在完成事务里一次性创建且对已有排队 / 运行中的去重",
    TaskType.SERIES_REFRESH: "只写系列清单表与数据目录里的图片缓存, 不动媒体库文件, 清单按系列 ID 合并, 重跑结果相同",
    TaskType.PERFORMER_FLAG_SYNC: "把名单来源整份同步进 performer-lists.db 再排重算, 不动文件, 重跑覆盖同一份",
    TaskType.PERFORMER_FLAG_RECOMPUTE: "只用已存名单全量重算标记表, 全进程内有锁, 重跑结果相同",
    TaskType.COMPILATION_SYNC: "收录关系按作品覆盖写入 compilations.db, 查过的不再查; 结果表整批替换, 重跑结果相同",  # (fork)
    TaskType.SCAN_INVALID: "只读遍历, 只产出清单",
    TaskType.OUTPUTS_CHECK: "只读核对, 只写核对结果行 (按行覆盖), 不改 NAS",
    TaskType.OUTPUTS_STALE_CHECK: "(fork) 只读清单 / 第二层 / 主库, 只写过期状态行 (按行覆盖), 不读 NAS、不改文件; 自动合并后排的那条丢了就没人再标「需要重写」",
    TaskType.VIDEO_INFO_BACKFILL: "只读容器头, 每读完一个写库, 已有片长的跳过 (中断后重提即接着做)",
    TaskType.SOURCES_BACKFILL: "只读主库写 sources.db, 幂等 (重跑不多出行), 回填前另存新备份",
    TaskType.SEMANTIC_INDEX: "按 (resource_url, content_hash) 全量比对, 只算缺的 / 变了的向量, 重跑只补没做完的",
    TaskType.SEMANTIC_BENCHMARK: "本机抽样测速, 不写向量库, 重跑只是再测一次",
    TaskType.TRANSCODE_REPLACE: "(fork) 每个文件动手前先把几个位置写库, 重跑按磁盘上还有哪些文件接着做 (transcode/replace.py)",
    TaskType.CLOUD115_SCAN: "(fork) 只读 115, 每列完一个目录写一次索引, 重跑接着列没列完的目录",
    TaskType.CLOUD115_APPLY: "(fork) 每一步先记账再改 115, 重跑先核实停在半路的那一步, 再接着做提交时看过、还没做完的项 (cloud115/settle.py); 中途改过归档方式就不执行",
    TaskType.RESCRAPE: "(fork) 只挑条目排后继, 后继与完成同一事务, 被打断时一个后继也没建",
    TaskType.RECOMPUTE: "(fork) 按当前规则和已存快照重算, 不动媒体库文件, 重跑结果相同",
    TaskType.LINEAGE_BACKFILL: "(fork) 只补第二层记录, 已记过的跳过",
    TaskType.SOURCE_GAP_SCAN: "(fork) 离线归类, 整表可重算, 重跑结果相同",
    TaskType.SOURCES_PAGES_CHECK: "(fork) 只读核对页面原文, 不写任何数据",
    TaskType.ACTOR_OVERVIEW_TRANSLATE: "(fork) 只补简介译文, 已译好的跳过",
    TaskType.NFO_FIELD_SYNC: "(fork) 按改名记录给 NFO 打补丁, 改过的文件里已没有旧名, 重跑只补没改到的; 单个文件先写临时文件再改名顶替",
    TaskType.NFO_TAG_REPAIR: "(fork) 先排 NFO 同步再改库, 已改好的片不再有要改的标签; 多排的同步重复做结果相同",
    TaskType.GENRE_CANONICALIZE: "(fork) 只改库 (不写 NFO), 类别名再收敛还是它自己, 已判过的映射在库里不再问模型",
    TaskType.NAME_LOCALIZE: "(fork) 只写中文版表, 分批写库, 已生成的跳过",
    TaskType.FACET_NAMES_SYNC: "(fork) 规则整批重算, 只改库, 重跑结果不变",
    TaskType.R18_IMPORT: "(fork) 导进临时库、校验后原子换名, 中断时正式库不动, 重跑结果相同",
    TaskType.DISCARD_MOVIE_NFO: "(fork) 只补写缺的 movie.nfo 副本, 内容相同的不动, 别人的文件不覆盖",
    TaskType.DISCARD_DATA_PACK: "(fork) 只补缺的 .data 包, 已有的不动, 上次中断写下的认领回来",
    # (fork) 下面几种改库后才排 NFO 同步 / 过期标记: 放回时另排全量过期检查 (``db/repos/task_transient.py`` 的 ``NFO_LAG_TYPES``)
    TaskType.FACET_DEDUP: "(fork) 每组合并连同审核行、译名表一个事务, 并掉的名字不再出现; 大模型分的组只进待审 (整批替换或按名字去重)",
    TaskType.ACTOR_DUP_MERGE: "(fork) 不调模型; 合并与审核行一个事务, 并掉的实体不再是候选, 待审按名字去重",
    TaskType.TAG_TRANSLATION_REPAIR: "(fork) 不调模型; 改名与译名表跟随一个事务, 已改好的不再改, 要删的译名行最后才删",
    TaskType.TAG_TRANSLATE_LEFTOVER: "(fork) 改库与写译名表一个事务, 已译的不再是候选, 译过的走翻译缓存",
    TaskType.REVIEW_REJUDGE: "(fork) 按冻结的预估逐行做, 本任务写过的行照已做计; 设置关掉冻结范围时重跑只报预估过期, 不写任何东西",
    # (fork, Q556) 用户 12-24: 重启之后应当能接着做
    TaskType.UPSCALE: "(fork) 成品另存、原图不动, 已有成品的跳过, 重跑只补没做完的",
    TaskType.POSTER_UPSCALE: "(fork) 按数据重新判定哪些还没做, 换下的库内海报进回收批次; 过了时间窗的开跑即停",
    TaskType.FILE_MARKS: "(fork) 一律用无水印原图按现状重做, 不叠加",
    TaskType.JAVLIBRARY_WANT: "(fork) 启动时先把写到一半的按意图退回待办, 写前读页面, 已是目标状态不写",
    TaskType.JAVLIBRARY_SYNC: "(fork) 只做用户批准过的决定, 写前记账, 结果不明的下次按账号现状核实",
    TaskType.ACTOR_PUSH: "(fork) 按现有人物资料覆盖写同一批条目, 重跑结果相同",
}
NO_REQUEUE_REASONS: dict[
    TaskType, str
] = {  # (fork) 被中断后记失败并进告警栏 (``scheduler/interrupted.py``), 由用户决定重试
    TaskType.ORGANIZE: "落盘只由用户本人发起, 绝不自动重排",
    TaskType.R18_ROLLBACK: "(fork) 两版库对调, 重跑会又换回去",
    TaskType.DELETE: "删除类",
    TaskType.DISCARD: "删除类: 挪走视频并清文件",
    TaskType.DISCARD_RESTORE: "动库里的视频文件, 中途状态要人看",
    TaskType.LEGACY_CLEANUP: "删除类: 把旧文件挪进回收站",
    TaskType.CLEANUP: "删除类: 删记录与资源文件",
    TaskType.TEST_MODE_UNDO: "按账本挪回文件, 半途状态要人看",
    TaskType.FORUM_SEARCH: "用用户的论坛账号下载附件, 可能扣额度",
}
REQUEUE_ON_SHUTDOWN: tuple[TaskType, ...] = tuple(REQUEUE_REASONS)
# (fork, Q229 复审) 启动清扫放回时计「被中断次数」(``retries``)、满 ``MAX_INTERRUPTS`` 次改标失败的类型 = 白名单里除逐片刮削外的类型.
# 为什么不含 SCRAPE / ACTOR_SCRAPE: 它们每次重启都会成批被放回 (开发版重启脚本本身就是强杀, 一个任务被强杀几次是常态), 单片 / 单个演员
# 的任务又短又无状态, 按次数判失败会把无辜的任务当崩溃元凶; 长任务 (整理、刷新、回填、索引等) 才可能是一跑就把进程弄崩的那个.
# 不按「本次启动时仍在 RUNNING」另算: 启动清扫看到的 RUNNING 行本来就都是上次没收尾的, 两种口径对同一批行等价, 按类型分更简单.
RESTART_COUNTED: tuple[TaskType, ...] = tuple(
    t for t in REQUEUE_REASONS if t not in (TaskType.SCRAPE, TaskType.ACTOR_SCRAPE)
)
MAX_INTERRUPTS = 3
INTERRUPT_GRACE_SECONDS = 120.0
"""(B8) 计数类型的任务认领后撑过这么久、或期间有过进度, 它的「被中断次数」(``retries``) 清零: 只有「一跑就崩」(不到这么久、没进展就被打断)
才算一次中断, 连续 ``MAX_INTERRUPTS`` 次才改标失败. 长任务被开发版强杀重启打断多少次都不会因此失败."""

_DEFAULT_SHUTDOWN_TIMEOUT = 3  # 与热配置 worker.shutdown_timeout 的默认值一致; 桌面壳 5 秒后强杀, 取更大的值没有意义
# 关闭时等待主循环 (含尚未结算的认领) 退出的兜底阈值; 正常路径只等它自己退出.
MAIN_LOOP_STOP_TIMEOUT = 5.0
SETTLE_RETRY_DELAYS_S: tuple[float, ...] = (1.0, 5.0, 15.0, 30.0)
"""(fork) 写任务终态时数据库也忙: 依次等这么久再写, 免得任务一直停在 RUNNING."""
# 主循环崩溃后的退避重启: 首次等待与单次上限, 每次崩溃翻倍直到上限.
LOOP_RESTART_DELAY = 1.0
LOOP_RESTART_MAX_DELAY = 60.0


_RETRY_PROMISE = "稍后自动只重做这几项"  # (fork) 排不上时按这句改写结果


class AsyncWorker:
    """任务执行循环, 以 ``is_main`` 标志控制是否认领.

    ``retire()`` 后主循环退出, 已认领任务继续运行; 调用方负责在活跃任务清零后释放该 worker 占用的资源.
    崩溃的主循环由 ``_supervise`` 退避重启, ``retire()`` 后不再拉起.
    """

    def __init__(
        self,
        repo: Repository,
        handlers: Mapping[TaskType, TaskHandler[Any, Any]],
        *,
        concurrency: int = 3,
        poll_interval: float = 2.0,
        start_interval: float = 0.0,
        shutdown_timeout: float = _DEFAULT_SHUTDOWN_TIMEOUT,
        event_bus: EventBus | None = None,
        log_dir: Path | None = None,
        get_hot: Callable[[], HotSettings] | None = None,
        external_active: Callable[[], int] | None = None,
        on_groups_settled: Callable[[Sequence[int]], Awaitable[None]] | None = None,  # (fork)
        on_groups_closing: Callable[[Sequence[int]], Awaitable[None]]
        | None = None,  # (fork) 程序关闭时代替 on_groups_settled
        max_parked: int = 0,
        extra_held_types: Callable[[], Collection[TaskType]]
        | None = None,  # (fork) 运行时才知道的搁置类型 (翻译后端在等条件)
        unavailable_sites: Callable[[], Collection[str]] | None = None,  # (fork)
    ):
        self._repo = repo
        self._handlers = handlers
        self._extra_held_types = extra_held_types
        self._concurrency = concurrency
        self._poll_interval = poll_interval
        self._start_interval = start_interval
        # 下一次允许认领的 monotonic 时刻; 暂停时改存剩余秒数, 恢复时重新计时, 使暂停期间不累计.
        self._next_claim_at = 0.0
        self._interval_left = 0.0
        self._shutdown_timeout = shutdown_timeout
        # (fork) 工作位软让位 (``slot_park``): 请求全在限速门前排队的任务让出名额, 最多 ``max_parked`` 个 (0 = 关, 同上游);
        # 信号量放宽同样的数, 占用数 (``occupied_count``) 才是并发上限的判据.
        self._parks = ParkRegistry(max_parked, on_change=self._on_parks_changed)
        self._semaphore = asyncio.Semaphore(concurrency + self._parks.max_parked)
        self._is_main = True
        # retire() 唤醒轮询中的主循环; 主循环自行退出, 不取消.
        self._stop_signal = asyncio.Event()
        # 任务结束时置位: 满载或某类型到了 ``worker.type_concurrency`` 上限而在轮询间隔里等着的主循环立刻回来认领,
        # 不必等满 ``poll_interval`` (整理这类一两秒的任务, 每轮空等 2 秒能让吞吐减半).
        self._slot_freed = asyncio.Event()
        self._main_task: asyncio.Task[None] | None = None
        self._active_tasks: dict[int, asyncio.Task[None]] = {}
        self._cancel_errors: dict[int, str] = {}  # (fork) 系统取消登记的错误文案, 取消落库时取走
        self._reached: dict[int, str] = {}  # (fork) 任务做到哪一步, 停机打断时写进错误
        self._active_types: dict[int, TaskType] = {}  # 按类型计数, 供 worker.type_concurrency 判断
        self._offline = OfflineLane()  # (fork) 在跑的离线刮削: 不等启动间隔, 另有上限
        self._done_queue: asyncio.Queue[int] = asyncio.Queue()  # 完成时 put task_id, 供外部精确同步
        self._event_bus = event_bus
        # 分组计数变化合并成每窗口一条推送, 不随任务逐条广播.
        self._group_updates = (
            TaskGroupUpdateThrottle(
                event_bus,
                before_emit=repo.refresh_task_group_status
                if on_groups_settled is None  # (fork) 分组状态刷新后再挂批量刮削后的自动查重
                else chain_after(
                    repo.refresh_task_group_status,
                    on_groups_settled,
                    closing=lambda: self._shutting_down,
                    on_closing=on_groups_closing,
                ),
                pending=self._pending_group_types,  # (fork)
            )
            if event_bus
            else None
        )
        self._log_dir = log_dir
        self._get_hot = get_hot
        # (fork) 只补抓某几站的刮削任务: 这些站现在发不出请求 (暂停 / 预算用完 / 登录熔断 / 过盾要人点) 时留队不出队, 见 ``site_hold``.
        self._unavailable_sites = unavailable_sites
        self._site_holds = SiteHolds()
        self._held_logged: frozenset[str] = frozenset()
        self._translation_hold = TranslationHold()  # (fork) 简介译文连续不合格: 队尾的重译任务等一会儿再出队
        # 其它 (已退役、仍在排空的) worker 正在跑的任务数; 认领时计入并发上限, 重建期间总数不超限.
        self._external_active = external_active
        self._active_recorders: dict[int, Recorder] = {}  # 未 finalize 的 Recorder, shutdown 时关闭
        self._cleanup_tasks: set[asyncio.Task[bool]] = set()  # 取消兜底写入, 保持引用
        self._paused = False
        self.claim_gate = ClaimGate()  # (fork)
        # shutdown_active 开始后为真: 此后的取消是关停所致; REQUEUE_ON_SHUTDOWN 类型不写终态, 留给关停清扫放回队列.
        self._shutting_down = False

    @property
    def is_main(self) -> bool:
        return self._is_main

    @property
    def active_count(self) -> int:
        return len(self._active_tasks)

    @property
    def occupied_count(self) -> int:
        """(fork) 占着工作位的任务数: 在跑的减去让位中的 (``slot_park``); 并发上限与重建期间的合计都按它算."""
        return len(self._active_tasks) - self._parks.count

    @property
    def parked_count(self) -> int:
        return self._parks.count

    def _on_parks_changed(self) -> None:
        self._slot_freed.set()  # (fork) 让位腾出了名额: 主循环立刻回来认领

    def handler(self, task_type: TaskType) -> TaskHandler[Any, Any] | None:
        """该类型任务当前的处理器; 供需要与处理器共用同一依赖 (如裁决器) 的调用方读取."""
        return self._handlers.get(task_type)

    @property
    def is_paused(self) -> bool:
        """暂停时循环仍在, 不再 claim 新任务; 已认领的继续执行."""
        return self._paused

    def set_paused(self, paused: bool) -> None:
        if self._paused == paused:
            return
        now = time.monotonic()
        if paused:
            self._interval_left = max(0.0, self._next_claim_at - now)
        else:
            self._next_claim_at = now + self._interval_left
        self._paused = paused
        logger.info("worker paused" if paused else "worker resumed")

    def retire(self) -> None:
        """停止认领; 主循环在当前迭代结束后退出. 不可逆, 重复调用无操作."""
        if not self._is_main:
            return
        self._is_main = False
        self._stop_signal.set()

    def start(self) -> None:
        self._stop_signal.clear()
        self._main_task = asyncio.create_task(self._supervise())

    async def _supervise(self) -> None:
        """守护主循环: 异常退出时退避重启, retire 后与正常退出一样返回.

        主循环是唯一的认领入口, 一次未捕获异常 (典型是写锁等待超时) 就会让调度器永久停止认领;
        崩溃只在退役与关闭路径经 ``wait_stopped`` 才能观察到, 运行期没有其它读取点. 重启前等待
        ``_stop_signal``, 使 retire 不必等满退避.
        """
        delay = LOOP_RESTART_DELAY
        while self._is_main:
            try:
                await self._run_loop()
                return
            except asyncio.CancelledError:
                raise
            except Exception as e:
                logger.error("worker main loop crashed, restarting", delay=delay, exc_info=e)
                failures.note("worker_loop", "任务队列一直出错, 排队的任务可能没在跑", e)  # (fork)
                with suppress(TimeoutError):
                    await asyncio.wait_for(self._stop_signal.wait(), delay)
                delay = min(delay * 2, LOOP_RESTART_MAX_DELAY)

    def cancel_main_loop(self) -> None:
        """关闭路径等待超时后调用; 取消主循环, 尚未结算的认领事务可能无法完整结束."""
        if self._main_task is not None:
            self._main_task.cancel()

    async def wait_stopped(self) -> None:
        """等主循环退出 (含认领结算).

        主循环崩溃由 ``_supervise`` 自行重启, 走到这里的异常来自 supervisor 自身; ``asyncio.wait``
        不因主循环被取消而向调用者抛出, 因此被取消与失败在此记录并继续.
        """
        main = self._main_task
        if main is None:
            return
        await asyncio.wait({main})
        if main.cancelled():
            logger.warning("worker main loop cancelled")
        elif main.exception() is not None:
            logger.error("worker main loop crashed", exc_info=main.exception())

    async def drain(self) -> None:
        """等主循环退出后再等活跃任务自然结束; 不取消、不清扫. 必须先 ``retire``."""
        await self.wait_stopped()
        if self._active_tasks:
            await asyncio.gather(*list(self._active_tasks.values()), return_exceptions=True)
        self._close_recorders()
        await self._close_group_updates()

    async def shutdown_active(self) -> None:
        """关闭专用: 限时等待活跃任务, 超时取消; 不取消主循环, 不清扫数据库.

        被取消的 ``REQUEUE_ON_SHUTDOWN`` 类型任务保持 RUNNING, 调用方须随后清扫 (``recover_interrupted_tasks``).
        """
        self._shutting_down = True
        active = list(self._active_tasks.values())
        if active:
            try:
                await asyncio.wait_for(asyncio.gather(*active, return_exceptions=True), timeout=self._shutdown_timeout)
            except TimeoutError:
                logger.warning(
                    "shutdown timeout, cancelling active tasks",
                    timeout=self._shutdown_timeout,
                    active_count=len(active),
                )
                for task in active:
                    task.cancel()
                await asyncio.gather(*active, return_exceptions=True)
        self._close_recorders()
        await self._close_group_updates()

    async def _close_group_updates(self) -> None:
        """关闭前先把登记中的分组变化推出去, 免得最后一个窗口里的计数丢失."""
        if self._group_updates is not None:
            try:
                await self._group_updates.aclose(flush=True)
            except Exception:
                logger.warning("flushing task group updates failed", exc_info=True)

    async def _pending_group_types(self, group_ids: list[int]) -> dict[int, list[str]]:
        """(fork) 各组还没做完的任务类型: ``held_types`` 里的排队任务要等用户放行, 不算."""
        held = self._get_hot().worker.held_types if self._get_hot is not None else ()
        return await self._repo.pending_task_types(group_ids, held)

    def notify_groups(self, group_ids: Iterable[int]) -> None:
        """入队 / 取消等不经 worker 的变化也走同一个合并节流; 未接事件总线时无操作."""
        if self._group_updates is not None:
            self._group_updates.mark_many(group_ids)

    def _close_recorders(self) -> None:
        for rec in list(self._active_recorders.values()):
            rec.close()
        self._active_recorders.clear()

    def _on_task_done(self, task_id: int, task: asyncio.Task[None]) -> None:
        """移除登记; 已登记但未首次调度即被取消的任务由兜底写入补终态."""
        self._active_tasks.pop(task_id, None)
        self._active_types.pop(task_id, None)
        self._parks.release(task_id)  # (fork) 让位中结束 (取消 / 崩溃 / 关停) 也要清掉登记
        self._offline.finished(task_id)  # (fork)
        self._slot_freed.set()
        if task.cancelled() and not self._shutting_down:
            cleanup = asyncio.create_task(self._repo.fail_running_task(task_id, error=self._cancel_error(task_id)))
            self._cleanup_tasks.add(cleanup)
            cleanup.add_done_callback(self._cleanup_tasks.discard)
        else:
            self._cancel_errors.pop(task_id, None)  # (fork) 取消请求没赶上, 不留登记

    def _running_counts(self) -> dict[TaskType, int]:
        """本 worker 在跑的任务按类型计数 (让位中的演员刮削不算)."""
        running: dict[TaskType, int] = {}
        for task_id, task_type in self._active_types.items():
            if task_type is TaskType.ACTOR_SCRAPE and self._parks.is_parked(task_id):
                continue  # (fork) 演员刮削让位中 (在等限速排队) 不占本类型名额, 否则补抓任务排队时新演员进不来
            running[task_type] = running.get(task_type, 0) + 1
        return running

    def _capped_types(self, caps: Mapping[TaskType, int]) -> set[TaskType]:
        """本 worker 在跑的任务里已达 ``worker.type_concurrency`` 上限的类型; 退役中的旧 worker 不计入 (重建期间可能短暂超出)."""
        if not caps:
            return set()
        running = self._running_counts()
        return {task_type for task_type, cap in caps.items() if running.get(task_type, 0) >= cap}

    def _blocked_sites(self) -> frozenset[str]:
        """(fork) 现在发不出请求的站 (站点会话总闸 + 最近一次「没发请求的推迟」记下的站); 变化时记一条 INFO."""
        blocked = merge_blocked(
            self._site_holds.active(), self._unavailable_sites() if self._unavailable_sites is not None else ()
        )
        if blocked != self._held_logged:
            logger.info(
                "single-site scrape tasks held in queue while the site is unavailable",
                sites=sorted(blocked),
                released=sorted(self._held_logged - blocked),
            )
            self._held_logged = blocked
        return blocked

    async def _claim(
        self,
        exclude: Collection[TaskType],
        *,
        fair_slots: int,
        payload_filters: Mapping[str, bool] | None = None,  # (fork) 离线通道按载荷筛选 (``offline_lane``)
    ) -> Task | None:
        if raw_archive.archive_blocked():  # (fork) 写不进归档时刮到了也存不下, 先不认领
            exclude = {*exclude, TaskType.SCRAPE, TaskType.ACTOR_SCRAPE}
        blocked = self._blocked_sites()
        extra: dict[str, Any] = {"skip_only_sites": blocked} if blocked else {}
        if paused := self._site_holds.active():  # (fork) 演员单站任务只按任务结果报过的暂停挡
            extra["skip_actor_sites"] = paused
        if TaskType.ACTOR_SCRAPE in self._handlers and (limits := actor_registry.running_task_limits()):
            extra["actor_site_limits"] = limits  # (fork) 慢站同时只取少数几位演员
        extra.update(payload_filters or {})  # (fork)
        if self._translation_hold.active():
            extra["skip_translation_retries"] = True
        if translation_gate().reason is not None:  # (fork) 后端在等条件: 手动重译也留队, 与横幅一致
            extra["skip_translation_only"] = True
        if self._get_hot is not None or self._extra_held_types is not None:  # (fork) 认领时再问一次扣住的类型
            extra["held_now"] = self._held_now
        return await self._claim_filtered(exclude, fair_slots=fair_slots, extra=extra)

    def _held_now(self) -> set[TaskType]:
        """(fork) 现在扣住不认领的类型: 设置里的 ``worker.held_types`` 加运行中条件扣住的; 已暂停时是全部类型."""
        if self._paused:  # 认领排队等写锁期间按下的暂停
            return set(TaskType)
        held = set(self._get_hot().worker.held_types) if self._get_hot is not None else set()
        if self._extra_held_types is not None:
            held.update(self._extra_held_types())
        return held

    async def _claim_filtered(
        self, exclude: Collection[TaskType], *, fair_slots: int, extra: Mapping[str, Any]
    ) -> Task | None:
        """认领下一个任务. ``fair_slots`` > 0 (``worker.fair_share``) 时先保证每种有排队的类型至少有这么多工作位, 再按优先级:

        1. 有优先级高于 ``FAIR_SHARE_BASE_PRIORITY`` 的排队任务 (交互 / 管理任务): 照旧最先, 按优先级取;
        2. 其余: 在跑个数不足 ``fair_slots`` 的类型里, 按优先级、创建时间取最靠前的一个;
        3. 都没有 (每种类型都已有名额): 回到全局按优先级.
        类型上限 / 暂停 / ``held_types`` / 互斥组由 ``exclude`` 照旧挡住; 同一类型内部始终按优先级、创建时间排."""
        if fair_slots <= 0:
            return await (
                self._repo.claim_next_task(exclude_types=exclude, **extra)
                if exclude or extra
                else self._repo.claim_next_task()
            )
        top = await self._repo.claim_next_task(
            exclude_types=exclude, min_priority=FAIR_SHARE_BASE_PRIORITY + 1, **extra
        )
        if top is not None:
            return top
        running = self._running_counts()
        starved = [t for t in await self._repo.queued_types(exclude) if running.get(t, 0) < fair_slots]
        if starved:  # 名额不足的类型之间仍按全局顺序 (优先级、创建时间)
            task = await self._repo.claim_next_task(exclude_types=exclude, only_types=starved, **extra)
            if task is not None:
                return task
        return await (
            self._repo.claim_next_task(exclude_types=exclude, **extra)
            if exclude or extra
            else self._repo.claim_next_task()
        )

    def _note_deferred_sites(self, result: Mapping[str, Any] | None) -> None:
        holds = holds_from_result(result)
        if holds:
            self._site_holds.hold(holds)
            logger.info("site deferred a request, holding its single-site scrape tasks", holds=holds)

    def _exclusive_blocked(self) -> set[TaskType]:
        """本 worker 在跑的任务所在互斥组里的其他类型 (本轮不认领); 退役中的旧 worker 不计入."""
        running = set(self._active_types.values())
        blocked: set[TaskType] = set()
        for group in MUTUALLY_EXCLUSIVE_TYPES:
            for task_type in running & group:
                blocked |= group - {task_type} if len(running & group) == 1 else group
        return blocked

    def _has_capacity(self) -> bool:
        external = self._external_active() if self._external_active is not None else 0
        return (
            self._semaphore._value > 0 and self.occupied_count + external < self._concurrency
        )  # (fork) 让位中的不占名额

    async def _run_loop(self) -> None:
        logger.info("worker started", concurrency=self._concurrency, poll_interval=self._poll_interval)

        while self._is_main:
            # 本轮判断之后才结束的任务会再置位, 下面的等待因而不会错过它.
            self._slot_freed.clear()
            held: Collection[TaskType] = ()
            exempt: Collection[TaskType] = ()
            type_caps: Mapping[TaskType, int] = {}
            fair_slots = 0
            offline_cap: int | None = None  # (fork)
            if self._get_hot is not None:
                worker_cfg = self._get_hot().worker
                held = worker_cfg.held_types
                exempt = worker_cfg.start_interval_exempt_types
                type_caps = {**DEFAULT_TYPE_CONCURRENCY, **worker_cfg.type_concurrency}
                fair_slots = worker_cfg.fair_share_slots if worker_cfg.fair_share else 0
                offline_cap = worker_cfg.offline_scrape_concurrency  # (fork)
            # 已到本类型并发上限的类型本轮不认领 (留在队列里), 与 held_types 一样按 exclude 处理.
            extra = self._extra_held_types() if self._extra_held_types is not None else ()
            exclude: Collection[TaskType] = {*held, *extra, *self._capped_types(type_caps), *self._exclusive_blocked()}
            interval_wait = 0.0
            if not self._paused:
                # 启动间隔: 认领一个受限类型的任务后等满再认领下一个; 可被 retire() 立刻唤醒.
                # 间隔未满时只认领免限类型与离线刮削 (它们不计时、也不推迟受限任务的下一次).
                interval_wait = self._next_claim_at - time.monotonic()
            # (fork) 按间隔与离线上限定本轮排除的类型与载荷筛选
            exclude, payload_filters = self._offline.claim_filters(
                exclude, cap=offline_cap, waiting=interval_wait > 0, exempt=exempt
            )

            # 未暂停且有空闲容量时认领; (fork) 类型全被排除时认领不到任何东西, 不查库, 照旧往下等
            if not self._paused and self._has_capacity() and not exclude.issuperset(TaskType):
                async with self.claim_gate.claiming:  # (fork) 认领到登记为执行中是一段, 挡认领的一方能等它做完
                    task = (
                        None
                        if self.claim_gate.held
                        else await self._claim(exclude, fair_slots=fair_slots, payload_filters=payload_filters)
                    )
                    failures.ok("worker_loop")  # (fork) 认领恢复了
                    if task is not None:
                        offline = is_offline_scrape(task.type, task.payload)  # (fork)
                        if self._start_interval > 0 and task.type not in exempt and not offline:
                            self._next_claim_at = time.monotonic() + self._start_interval
                        task_id = task.id
                        assert task_id is not None
                        if offline:  # (fork)
                            self._offline.started(task_id)
                        claimed = asyncio.create_task(self._execute(task))
                        self._active_tasks[task_id] = claimed
                        self._active_types[task_id] = task.type
                        claimed.add_done_callback(lambda done, tid=task_id: self._on_task_done(tid, done))
                if task is not None:
                    continue  # 立即检查更多任务, 不等待 poll_interval

            # 可被 retire() 或任务结束立刻唤醒, 不必等满 poll_interval; 间隔期间没领到时, 间隔一满就回来认领受限任务.
            wait = min(self._poll_interval, interval_wait) if interval_wait > 0 else self._poll_interval
            await self._sleep_until_woken(wait)

        logger.info("worker stopped")

    async def _sleep_until_woken(self, timeout: float) -> None:
        """等满 ``timeout``, 或被 ``retire()`` / 任务结束提前唤醒."""
        waiters = {
            asyncio.ensure_future(self._stop_signal.wait()),
            asyncio.ensure_future(self._slot_freed.wait()),
        }
        try:
            await asyncio.wait(waiters, timeout=timeout, return_when=asyncio.FIRST_COMPLETED)
        finally:
            for waiter in waiters:
                waiter.cancel()

    def _cancel_error(self, task_id: int) -> str:
        """(fork) 取消落库的文案: 系统取消 (API ``by=system``) 登记过就用它; 程序关闭打断的写「应用关闭」并带上做到哪一步;
        否则「已由用户取消」."""
        registered = self._cancel_errors.pop(task_id, None)
        reached = self._reached.pop(task_id, None)
        if registered is not None:
            return registered
        if not self._shutting_down:
            return CANCEL_ERROR
        return f"{SHUTDOWN_ERROR} ({reached})" if reached else SHUTDOWN_ERROR

    async def cancel_task(self, task_id: int, error: str | None = None) -> bool:
        asyncio_task = self._active_tasks.get(task_id)
        if asyncio_task is None:
            return False
        if error is not None and error != CANCEL_ERROR:
            self._cancel_errors[task_id] = error  # (fork)
        asyncio_task.cancel()
        logger.info("task cancellation requested", task_id=task_id)
        return True

    async def _execute(self, task: Task) -> None:
        assert task.id is not None
        task_id = task.id
        task_type_str = str(task.type)

        structlog.contextvars.clear_contextvars()
        structlog.contextvars.bind_contextvars(task_id=task_id, task_type=task_type_str)
        # 任务内再入队的任务 (整理 / 审核重试等) 默认落在同一请求分组.
        current_group_id.set(task.group_id)
        if self._group_updates is not None:
            self._group_updates.mark(task.group_id)

        # (fork) 让位: 任务里的请求全在限速门前排队满几秒就让出工作位 (``concurrency/net_activity``); 没开让位 (max_parked=0) 不绑.
        # 任务优先级绑进上下文: 限速门前排队时优先级高的先放行 (``concurrency/priority``).
        lease = SlotLease(task_id, self._parks) if self._parks.max_parked > 0 else None
        activity = NetActivity(lease.park, lease.unpark) if lease is not None else None
        try:
            # (fork) 任务写的记录算到任务号上, 不算到恰好在途的请求头上.
            with bind_activity(activity), bind_task_priority(task.priority), operator_context.as_task(task_id):
                await self._execute_claimed(task, lease)
                if self._get_hot is not None:  # (fork, Q135) 这次任务改过的 NFO 让 Emby 刷新
                    try:
                        await nfo_changes.refresh_changed_nfos(self._get_hot().media_server)
                    except Exception:
                        logger.warning("emby refresh failed", task_id=task_id, exc_info=True)
        except asyncio.CancelledError:
            # 取消落在信号量等待 / recorder 初始化 / 完成事务等无终态窗口: 条件补写后传播.
            current = asyncio.current_task()
            if current is not None:
                current.uncancel()
            if not (self._shutting_down and task.type in REQUEUE_ON_SHUTDOWN):
                with suppress(Exception):
                    await asyncio.shield(self._repo.fail_running_task(task_id, error=self._cancel_error(task_id)))
            raise
        finally:
            if activity is not None:  # (fork) 收回让位, 之后的计数变化不再触发
                activity.close()
            # 终态与后继都已落库: 该组的计数要再推一次 (与起点那次一起被窗口合并).
            if self._group_updates is not None:
                self._group_updates.mark(task.group_id)

    async def _settle[T](self, write: Callable[[], Awaitable[T]]) -> T:
        """(fork) 写任务状态; 一时资源不够时隔一会再写."""
        for delay in SETTLE_RETRY_DELAYS_S:
            try:
                return await write()
            except Exception as e:
                if transient_reason(e) is None:
                    raise
                logger.warning("database busy while saving task state, retrying", delay=delay, error=type(e).__name__)
                await asyncio.sleep(delay)
        return await write()

    async def _retry_count(self, task_id: int) -> int:
        """(fork) 这个任务 (链) 已经自动再试过几次."""
        current = await self._settle(lambda: self._repo.get_task(task_id))
        state = ((current.result if current is not None else None) or {}).get(TRANSIENT_KEY) or {}
        return int(state.get("count") or 0)

    async def _fail_or_defer(
        self,
        task: Task,
        error: str,
        cause: BaseException | str,
        result: dict[str, object] | None,
        plan: RetryPlan | None = None,
        no_retry: bool = False,
        followups: Sequence[tuple[str, TaskType, dict[str, object], int]] = (),
    ) -> str | None:
        """(fork) 一时资源不够且重跑无害, 或网络类暂时失败的任务退回队列 (返回 ``None``); 否则记失败, 返回落库的错误文案.
        ``plan`` 是处理器给的重试办法 (只重做没做成的部分)."""
        assert task.id is not None
        task_id = task.id
        reason = transient_reason(cause)
        allowed: Collection[TaskType] = REQUEUE_ON_SHUTDOWN
        payload: dict | None = None
        # 调度器自己管退避的, 和不联网的离线任务
        own = bool((task.payload or {}).get("own_retry") or (task.payload or {}).get("offline"))
        if reason is None and not (no_retry or own):
            allowed = NETWORK_RETRY_TYPES
            if plan is not None and plan.network:
                reason, payload = plan.reason, plan.payload
            else:
                reason = network_reason(cause)
        if reason is not None and task.type in allowed:
            done = await self._retry_count(task_id)
            if done < len(RETRY_DELAYS_S):
                delay = RETRY_DELAYS_S[done]
                note = f"{reason}, 约 {delay / 60:g} 分钟后自动再试 (第 {done + 1}/{len(RETRY_DELAYS_S)} 次)"
                await self._settle(
                    lambda: self._repo.defer_task(
                        task_id, count=done + 1, not_before=time.time() + delay, note=note, payload=payload
                    )
                )
                logger.warning("task deferred, temporary failure", reason=reason, attempt=done + 1)
                return None
            error = f"自动再试 {done} 次后仍因{reason}没做成: {error}"
            result = {**(result or {}), TRANSIENT_KEY: {"count": done}}
        elif reason is not None and transient_reason(cause) is not None:
            error = f"{reason} (这类任务不自动重跑, 请稍后手动重试): {error}"
        if followups:
            await self._settle(lambda: self._repo.complete_task_with_followups(task_id, result, followups, error=error))
        else:
            await self._settle(lambda: self._repo.fail_task(task_id, error=error, result=result))
        return error

    async def _retry_not_queued(self, task: Task, plan: RetryPlan, error: Exception) -> None:
        """(fork) 自动重试没排上: 告警, 并把结果里「稍后自动只重做」那句改掉."""
        assert task.id is not None
        task_id = task.id
        failures.item(
            "partial_retry_lost",
            task_id,
            "有 {n} 个任务的自动重试没排上",
            f"任务 #{task_id} ({plan.reason}): {failures.reason_of(error)}",
            hint="到任务页打开这个任务, 点「重做失败项」",
        )
        try:
            await self._settle(
                lambda: self._repo.reword_task_warnings(task_id, _RETRY_PROMISE, "自动重试没排上, 请手动重做失败项")
            )
        except Exception:
            logger.warning("rewording retry warning failed", task_id=task_id, exc_info=True)

    async def _queue_partial_retry(self, task: Task, plan: RetryPlan, done: int) -> None:
        """(fork) 任务做完了但有一部分没做成: 排一个只重做那部分的后继."""
        assert task.id is not None and plan.payload is not None
        now = time.time()
        # 网址还在再试间隔内: 早于它到期去取是空转
        not_before = max(now + RETRY_DELAYS_S[done], plan.not_before or 0.0)
        note = (
            f"{plan.reason}, 约 {(not_before - now) / 60:.0f} 分钟后自动再试 (第 {done + 1}/{len(RETRY_DELAYS_S)} 次)"
        )
        parent_id, payload = task.id, plan.payload
        try:
            await self._settle(
                lambda: self._repo.create_retry_task(
                    parent_id, payload, count=done + 1, not_before=not_before, note=note
                )
            )
        except Exception as e:
            logger.warning("queueing partial retry failed", task_id=task.id, exc_info=True)
            await self._retry_not_queued(task, plan, e)

    def _partial_retry(self, task: Task, result: TaskResult[Any]) -> tuple[RetryPlan | None, int]:
        """(fork) 成功结果里要重做的部分: ``(要排的办法, 已试次数)``; 同时在结果里记「完成但有问题」."""
        plan = result.retry
        if (
            plan is None
            or plan.payload is None
            or not plan.network
            or task.type not in NETWORK_RETRY_TYPES
            or (task.payload or {}).get("own_retry")
            or (task.payload or {}).get("offline")
        ):
            return None, 0
        done = int(((task.result or {}).get(TRANSIENT_KEY) or {}).get("count") or 0)
        too_far = plan.not_before is not None and plan.not_before - time.time() > RETRY_MAX_WAIT_S
        exhausted = done >= len(RETRY_DELAYS_S) or too_far  # 要等太久的也到此为止, 不长期占着排队
        if not exhausted:
            then = _RETRY_PROMISE
        elif too_far:
            then = "一直连不上, 暂不自动再试, 可以手动重做"
        else:
            then = f"自动再试 {done} 次后仍没做成"
        result.warnings.append(
            TaskWarning(step="网络请求", subject=f"{plan.items} 项", reason=f"{plan.reason}; {then}", count=1)
        )
        return (None if exhausted else plan), done

    async def _execute_claimed(self, task: Task, lease: SlotLease | None = None) -> None:
        assert task.id is not None
        task_id = task.id
        task_type_str = str(task.type)

        async with self._semaphore:
            handler = self._handlers.get(task.type)

            if handler is None:
                await self._repo.fail_task(task_id, error=f"任务类型 {task.type} 没有处理器")
                self._done_queue.put_nowait(task_id)
                return

            try:
                typed_payload = handler.parse_payload(task.payload)
            except (TypeError, KeyError, ValueError) as e:
                await self._repo.fail_task(task_id, error=f"参数无效: {e}")
                self._done_queue.put_nowait(task_id)
                return

            # (fork) 开跑前的检查 (补抓的站在任务创建之后已有新的成功结果等): 当场完成, 不跑管线、不建记录.
            try:
                early = await handler.preflight(typed_payload, task.created_at)
            except Exception:
                logger.warning("task preflight failed, running normally", task_id=task_id, exc_info=True)
                early = None
            if early is not None and early.success:
                await self._settle(lambda: self._repo.complete_task(task_id, early.as_dict()))
                logger.info("task skipped before running", task_type=task_type_str)
                if self._event_bus:
                    done = {"task_id": task_id, "type": task_type_str, "group_id": task.group_id}  # (fork)
                    await self._event_bus.emit(EventType.TASK_COMPLETED, done)
                self._done_queue.put_nowait(task_id)
                return

            alive_marked = False

            async def _mark_alive() -> None:
                """(B8) 这次运行已撑过宽限期或有了进展: 清掉累计的被中断次数 (只对计数类型, 每次运行只清一次)."""
                nonlocal alive_marked
                if alive_marked or task.type not in RESTART_COUNTED:
                    return
                alive_marked = True  # 先占住: 进度与宽限期可能同时进来
                try:
                    await self._repo.clear_interrupt_count(task_id)
                except Exception:
                    alive_marked = False  # (fork) 没清成: 下次有进展或再过一个宽限期再试
                    logger.warning("clear interrupt count failed", task_id=task_id, exc_info=True)

            async def _alive_after_grace() -> None:
                while True:
                    await asyncio.sleep(INTERRUPT_GRACE_SECONDS)
                    await _mark_alive()
                    if alive_marked or task.type not in RESTART_COUNTED:
                        return

            progress_seen = 0  # 认领时没有进度; 只有真正前进 (current > 0 且超过已报告的) 才算有进展, 开头报 0 不算

            async def _report_progress(current_val: int, total: int, message: str = "") -> None:
                nonlocal progress_seen
                if total > 0:  # (fork)
                    self._reached[task_id] = f"停在第 {current_val}/{total} 项" + (
                        f", {message}" if any("\u4e00" <= c <= "\u9fff" for c in message) else ""
                    )
                if current_val > progress_seen:
                    progress_seen = current_val
                    await _mark_alive()
                if self._event_bus:
                    await self._event_bus.emit(
                        EventType.TASK_PROGRESS,
                        {"task_id": task_id, "current": current_val, "total": total, "message": message},
                    )

            handler.set_progress_callback(_report_progress)

            rec: Recorder | None = None
            if self._log_dir is not None:
                try:
                    started = await self._repo.get_task(task_id) or task
                    hot = self._get_hot() if self._get_hot is not None else HotSettings()
                    rec = Recorder.begin(self._log_dir, started, hot)
                    self._active_recorders[task_id] = rec
                except Exception:
                    logger.exception("task recorder begin failed", task_id=task_id)
                    rec = None

            if self._event_bus:
                await self._event_bus.emit(EventType.TASK_STARTED, {"task_id": task_id, "type": task_type_str})

            start_time = time.monotonic()

            def _queued_s() -> float:
                """(fork) 这次运行让出工作位的累计秒数."""
                return round(lease.queued_s, 2) if lease is not None else 0.0

            # mode="json": payload 经 WS 广播时会被 json 序列化, set/enum/Path 等需先转为原生类型,
            # 否则 EventBus.broadcast 序列化失败 (见 events.py 对该类异常的处理).
            payload_dump = (
                typed_payload.model_dump(mode="json") if isinstance(typed_payload, BaseModel) else typed_payload
            )
            logger.info("task started", payload=payload_dump)

            def _debug_capture() -> bool:
                if self._get_hot is None:
                    return False
                return self._get_hot().logging.debug_capture

            def _capture_flags() -> tuple[bool, bool]:
                if self._get_hot is None:
                    return False, False
                cfg = self._get_hot().logging
                return cfg.debug_capture_images, cfg.debug_capture_videos

            def _failure_payload() -> dict[str, object] | None:
                """崩溃 / 取消时让 handler 补一份失败载荷; 钩子出错不影响失败处理."""
                try:
                    failure = handler.failure_result(typed_payload)
                except Exception:
                    logger.exception("failure result build failed", task_id=task_id)
                    return None
                return TaskResult(success=False, result=failure).as_dict()

            async def _finalize_recorder(*, success: bool, error: str | None) -> None:
                if rec is None:
                    return
                try:
                    final = await self._repo.get_task(task_id) or task
                    images, videos = _capture_flags()
                    rec.finalize(
                        final,
                        success=success,
                        error=error,
                        debug_capture=_debug_capture(),
                        capture_images=images,
                        capture_videos=videos,
                    )
                except Exception:
                    logger.exception("task recorder finalize failed", task_id=task_id)
                    rec.close()

            grace_timer = asyncio.create_task(_alive_after_grace(), name=f"interrupt-grace-{task_id}")
            try:
                try:
                    result = await task_issues.run_collecting(handler, typed_payload)  # (fork)
                    result = task_outcome.judge(  # (fork) 全部没做成记失败, 部分没做成记「完成但有问题」
                        task.type,
                        task.payload or {},
                        result,
                        network=result.llm_unreachable,
                    )
                except asyncio.CancelledError:
                    duration_s = round(time.monotonic() - start_time, 2)
                    if self._shutting_down and task.type in REQUEUE_ON_SHUTDOWN:
                        logger.info("task interrupted by shutdown", duration_s=duration_s)
                        await _finalize_recorder(success=False, error=SHUTDOWN_ERROR)
                        self._done_queue.put_nowait(task_id)
                        return
                    logger.info("task cancelled", duration_s=duration_s)
                    cancel_error = self._cancel_error(task_id)  # (fork)
                    await self._repo.fail_running_task(task_id, error=cancel_error, result=_failure_payload())
                    await _finalize_recorder(success=False, error=cancel_error)
                    if self._event_bus:
                        await self._event_bus.emit(
                            EventType.TASK_FAILED,
                            {"task_id": task_id, "type": task_type_str, "error": cancel_error},
                        )
                    self._done_queue.put_nowait(task_id)
                    return
                except Exception as e:
                    duration_s = round(time.monotonic() - start_time, 2)
                    line, raw = describe(e)  # (fork) 一句中文说明加下一步, 原文放详情
                    crash_error = scrub_text(line)  # 异常文本可能带配置原文 (Q116), 入库 / 事件 / 记录前遮蔽
                    logger.exception(
                        "task crashed", error=scrub_text(raw or line), duration_s=duration_s, queued_s=_queued_s()
                    )
                    payload_on_fail = _failure_payload()
                    if raw is not None:
                        payload_on_fail = {**(payload_on_fail or {}), ERROR_DETAIL_KEY: scrub_text(raw)}
                    saved = await self._fail_or_defer(task, crash_error, e, payload_on_fail)  # (fork)
                    await _finalize_recorder(success=False, error=saved or crash_error)
                    if self._event_bus and saved is not None:
                        await self._event_bus.emit(
                            EventType.TASK_FAILED,
                            {"task_id": task_id, "type": task_type_str, "error": saved},
                        )
                    self._done_queue.put_nowait(task_id)
                    return

                if result.paused_sites:  # (fork) 来源暂停: 同站的单站任务暂缓出队
                    holds = {s: result.pause_left.get(s, BROWSER_PAUSED_HOLD_S) for s in result.paused_sites}
                    self._site_holds.hold(holds)
                if result.postpone is not None:  # (fork) 原样放回队列: 优先级与重试次数不变, 不算失败
                    note, count = result.postpone, await self._retry_count(task_id)
                    wait_s = min(
                        (result.pause_left.get(s, BROWSER_PAUSED_HOLD_S) for s in result.paused_sites),
                        default=BROWSER_PAUSED_HOLD_S,
                    )
                    await self._settle(
                        lambda: self._repo.defer_task(task_id, count=count, not_before=time.time() + wait_s, note=note)
                    )
                    logger.info("task postponed, source paused", sites=list(result.paused_sites))
                    await _finalize_recorder(success=False, error=note)
                    self._done_queue.put_nowait(task_id)
                    return
                if task.type is TaskType.SCRAPE:
                    self._note_deferred_sites(result.as_dict())  # (fork) 站点「没发请求的推迟」: 同站的单站任务暂缓出队
                    self._translation_hold.note(result.as_dict())  # (fork)
                if result.success:
                    duration_s = round(time.monotonic() - start_time, 2)
                    followups = [(f.key, f.task_type, f.payload, f.priority) for f in (result.followups or [])]
                    again, tried = self._partial_retry(task, result)  # (fork) 须在 as_dict 之前
                    done_result = result.as_dict()
                    if result.retry is not None and result.retry.payload is not None:  # (fork) 「重做失败项」用
                        done_result = {**(done_result or {}), RESULT_REDO_KEY: result.retry.payload}
                    try:
                        await self._settle(  # (fork) 结果已经算出来了: 数据库忙就隔一会再写, 不重跑
                            lambda: self._repo.complete_task_with_followups(task_id, done_result, followups)
                        )
                    except Exception as e:
                        followup_error = scrub_text(str(e))
                        logger.exception(
                            "task complete with followups failed",
                            error=followup_error,
                            duration_s=duration_s,
                            queued_s=_queued_s(),
                        )
                        saved = await self._fail_or_defer(task, followup_error, e, None)  # (fork)
                        await _finalize_recorder(success=False, error=saved or followup_error)
                        if self._event_bus and saved is not None:
                            await self._event_bus.emit(
                                EventType.TASK_FAILED,
                                {"task_id": task_id, "type": task_type_str, "error": saved},
                            )
                        self._done_queue.put_nowait(task_id)
                        return
                    logger.info(
                        "task completed",
                        duration_s=duration_s,
                        queued_s=_queued_s(),
                        followups=[key for key, _, _, _ in followups],
                    )
                    if again is not None:  # (fork)
                        await self._queue_partial_retry(task, again, tried)
                    await _finalize_recorder(success=True, error=None)
                    if self._event_bus:
                        await self._event_bus.emit(
                            EventType.TASK_COMPLETED,
                            {"task_id": task_id, "type": task_type_str, "group_id": task.group_id},
                        )
                else:
                    duration_s = round(time.monotonic() - start_time, 2)
                    err = scrub_text(result.error or "任务没做成, 处理器没有给出原因: 看任务日志")
                    result_dict = result.as_dict()
                    if result_dict and isinstance(result_dict.get("error"), str):
                        result_dict = {**result_dict, "error": scrub_text(result_dict["error"])}  # 入库前遮蔽 (Q116)
                    if result.error_kind is not None:  # (fork) 永久性失败的类别记进结果, 任务页据此不给重试
                        result_dict = {**(result_dict or {}), RESULT_ERROR_KIND_KEY: result.error_kind.value}
                    kept = (result.followups or []) if result.keep_followups else []  # (fork)
                    after = [(f.key, f.task_type, f.payload, f.priority) for f in kept]
                    saved = await self._fail_or_defer(task, err, err, result_dict, result.retry, result.no_retry, after)
                    logger.warning(
                        "task failed",
                        error=saved or err,
                        duration_s=duration_s,
                        queued_s=_queued_s(),
                        deferred=saved is None,
                    )
                    await _finalize_recorder(success=False, error=saved or err)
                    if self._event_bus and saved is not None:
                        await self._event_bus.emit(
                            EventType.TASK_FAILED,
                            {"task_id": task_id, "type": task_type_str, "error": saved},
                        )

                self._done_queue.put_nowait(task_id)
            finally:
                grace_timer.cancel()
                self._reached.pop(task_id, None)  # (fork)
                if rec is not None:
                    self._active_recorders.pop(task_id, None)
                    rec.close()
