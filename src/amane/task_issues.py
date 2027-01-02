"""(fork) 任务里某一步没做成、但任务本身照常完成: 记下来, 落进任务结果的「完成但有问题」 (``task_warnings``).

出错的地方调 ``warn``; worker 用 ``run_collecting`` 跑处理器, 结束时把记下的并进 ``TaskResult.warnings``.
收集器挂在上下文变量上, 子任务与 ``asyncio.to_thread`` 里同样记得到. 不在任务里时 (接口、后台循环) 退回告警栏.
"""

from __future__ import annotations

from contextvars import ContextVar
from typing import TYPE_CHECKING

from . import failures
from .task_warnings import TaskWarning

if TYPE_CHECKING:
    from pydantic import BaseModel

    from .handlers.protocol import TaskHandler, TaskResult

MAX_ITEMS = 200
"""一个任务最多记这么多条不同的问题, 超出的只计条数."""

CONSECUTIVE_WINDOW_S = 600.0
"""任务外的问题没有「做成了」的信号: 两次失败隔得比这久就不算连续."""

_UNREACHABLE = frozenset({"unreachable", "timeout"})
"""``llm.failures.TranslationFailureKind`` 里属连不上的值."""
_BUSY = frozenset({429, 500, 502, 503, 504})

_sink: ContextVar[dict[tuple[str, str, str], TaskWarning] | None] = ContextVar("task_issues", default=None)


_fatal: ContextVar[dict[str, None] | None] = ContextVar("task_fatal", default=None)


def fail(reason: str) -> None:
    """(fork) 处理器照常跑完, 但任务要记失败且不自动重试 (例: 库比程序新, 抓到的第一层内容没存下). 不在任务里时什么都不做."""
    items = _fatal.get()
    if items is not None:
        items[failures.reason_of(reason)] = None


def warn(
    step: str,
    subject: str,
    reason: BaseException | str,
    *,
    code: str = "",
    params: dict[str, str] | None = None,  # (fork)
) -> None:
    """``step`` 这一步对 ``subject`` 没做成. 同一步同一对象同一原因只记一条并累计次数."""
    text = failures.reason_of(reason)
    items = _sink.get()
    if items is None:
        failures.note(f"task_issue:{step}", f"{step}一直没做成", text, window=CONSECUTIVE_WINDOW_S)
        return
    key = (step, subject, text)
    if key not in items and len(items) >= MAX_ITEMS:
        key = (step, "其余", "")
        text = "条数太多, 明细见任务日志"
        subject = "其余"
    if key in items:
        items[key].count += 1
    else:
        items[key] = TaskWarning(step=step, subject=subject, reason=text, code=code, params=params or {})


async def run_collecting[P: BaseModel | dict, R: BaseModel | dict](
    handler: TaskHandler[P, R], payload: P
) -> TaskResult[R]:
    """跑一个处理器并收下它途中记的问题."""
    from .llm.failures import collect_failures  # 放函数里: ``net.http`` 引本模块, 模块级引 ``llm`` 会成环
    from .llm.fallback import collect_fallbacks

    items: dict[tuple[str, str, str], TaskWarning] = {}
    token = _sink.set(items)
    fatal: dict[str, None] = {}  # (fork)
    fatal_token = _fatal.set(fatal)
    try:
        with collect_failures() as llm, collect_fallbacks() as fallbacks:
            result = await handler.handle(payload)
    finally:
        _sink.reset(token)
        _fatal.reset(fatal_token)
    if fatal:  # (fork) 后继任务照建: 它们自己写不进时一样记失败
        result.success = False
        result.keep_followups = True
        result.no_retry = True
        result.retry = None
        result.error = "; ".join([*([result.error] if result.error else []), *fatal])
    result.warnings.extend(items.values())
    result.llm_fallbacks = fallbacks.summary()
    if any(event.kind in _UNREACHABLE or (event.status_code or 0) in _BUSY for event in llm.failures):
        result.llm_unreachable = "翻译 / 模型服务连不上"
    return result


def warn_late_cancel(subject: str) -> None:
    """(fork, Q610) 取消来时已在不可打断的最后一段: 任务按完成记, 在结果里说明."""
    warn("取消来晚了", subject, "取消来时已在最后一段, 已经做完", code="cancel_too_late")
