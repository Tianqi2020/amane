"""(fork) 交互任务排在批量刮削前面: 用户在界面上点出来的任务提档, 批量刮削、自动查重这类大量排队的保持原优先级.

``claim_next_task`` 按 ``priority DESC, created_at ASC`` 认领, 所有类型共用同一批工作位; 用户点的任务默认优先级 0, 与批量刮削 (也是 0)
按创建时间排队, 前面压着几百个刮削时要等几十分钟. 这里只决定入队时的优先级, 认领逻辑不动:

- 暂停与 ``held_types`` 对交互任务同样生效;
- 互斥组 (``MUTUALLY_EXCLUSIVE_TYPES``) 与类型上限 (``type_concurrency``) 不变, 提档救不了它们;
- ``start_interval`` 对交互任务同样生效.

接入点只在 API 路由层 (标 ``(fork) 交互任务提档``). 设置 ``worker.interactive_priority`` 为 0 = 关闭, 回到旧行为; 路由每次读 ``config.hot``, 改了即时生效.
"""

from typing import TYPE_CHECKING

import structlog

from ..enums import TaskType

if TYPE_CHECKING:
    from ..config import HotSettings
    from ..db.repository import Repository

logger = structlog.get_logger()

INTERACTIVE_TYPES: frozenset[TaskType] = frozenset(
    {
        TaskType.REVIEW_REJUDGE,
        TaskType.ACTOR_DUP_MERGE,
        TaskType.FACET_DEDUP,
        TaskType.FACET_NAMES_SYNC,
        TaskType.GENRE_CANONICALIZE,
        TaskType.TAG_TRANSLATE_LEFTOVER,
        TaskType.OUTPUTS_CHECK,
        TaskType.SOURCES_BACKFILL,
        TaskType.PERFORMER_FLAG_SYNC,
        TaskType.JAVLIBRARY_SYNC,
        TaskType.DISCARD,
        TaskType.DISCARD_RESTORE,
        TaskType.DISCARD_MOVIE_NFO,
        TaskType.TEST_MODE_UNDO,
        TaskType.SERIES_REFRESH,
        TaskType.ACTOR_SCRAPE,
        TaskType.ACTOR_OVERVIEW_TRANSLATE,
    }
)
"""用户手动点出来的类型. 自动派生的 (刮削后继、自动查重排出的合并、重审排出的刮削) 不走这里."""

MAX_INTERACTIVE_BATCH = 3
"""同一次提交里同一类型超过这么多个就当批量 (例如一次提交 100 个演员刮削), 不提档."""


def interactive_priority(hot: HotSettings, task_type: TaskType, count: int = 1) -> int:
    """用户手动提交的任务的入队优先级: 交互类型且不是大批量时取 ``worker.interactive_priority``, 否则 0."""
    if task_type not in INTERACTIVE_TYPES or count > MAX_INTERACTIVE_BATCH:
        return 0
    return hot.worker.interactive_priority


ALWAYS_ALIGNED: frozenset[TaskType] = frozenset({TaskType.REVIEW_REJUDGE})
"""启动时排队中的这些类型一律提档 (重审没有批量排队的用法)."""
DRY_RUN_ALIGNED: frozenset[TaskType] = frozenset(
    {
        TaskType.ACTOR_DUP_MERGE,
        TaskType.FACET_DEDUP,
        TaskType.FACET_NAMES_SYNC,
        TaskType.GENRE_CANONICALIZE,
        TaskType.TAG_TRANSLATE_LEFTOVER,
    }
)
"""这五种带 ``dry_run`` 的预演由用户手动点出来; 它们的真执行 (``dry_run`` 为假) 也可能由自动查重排出, 不动."""


async def align_queued_priorities(repo: Repository, hot: HotSettings) -> int:
    """(fork) 启动时校正排队中的存量 (出错只记日志, 不挡启动): 提档到设置值; 设置为 0 时把本功能留下的 10 改回 0."""
    try:
        changed = await repo.align_interactive_priority(
            hot.worker.interactive_priority, always=ALWAYS_ALIGNED, when_dry_run=DRY_RUN_ALIGNED
        )
    except Exception:
        logger.warning("interactive priority align failed", exc_info=True)
        return 0
    if changed:
        logger.info("queued interactive tasks priority aligned", changed=changed, value=hot.worker.interactive_priority)
    return changed
