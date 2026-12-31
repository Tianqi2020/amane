from abc import ABC, abstractmethod
from collections.abc import Callable, Coroutine
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

from pydantic import BaseModel

from ..db.models import TaskErrorKind, TaskType
from ..task_warnings import TaskWarning, merge_into  # (fork)

type ProgressCallback = Callable[[int, int, str], Coroutine[Any, Any, None]]


class FollowupTask(BaseModel):
    """后继任务只经 TaskResult.followups 进入完成事务; handler 不能直接写队列."""

    key: str
    """父节点内后继语义键 (扇出须含实体 id, 如 scrape:{media_file_id}); 同父同名只留一条."""
    task_type: TaskType
    payload: dict
    """已完成绑定的类型化 payload; handler 自己组装, 不能透传父任务字段."""
    priority: int = 0


@dataclass(frozen=True)
class RetryPlan:
    """(fork) 这次有一部分 (或全部) 是网络类暂时失败: 过一会只重做这部分. ``payload`` 为 ``None`` 时原样重做."""

    reason: str
    payload: dict | None = None
    items: int = 0
    """没做成的项数 (站数、条数)."""
    network: bool = True
    """原因是网络类暂时失败, 可以自动重做; 否则只给用户手动的「重做失败项」."""
    not_before: float | None = None
    """要重做的网址都还在再试间隔内时, 最早到期的时刻: 早于它重做取不到."""


@dataclass
class TaskResult[R: BaseModel | dict]:
    success: bool
    result: R | None = None
    error: str | None = None
    followups: list[FollowupTask] = field(default_factory=list)
    error_kind: TaskErrorKind | None = None  # (fork) 失败原因类别; 对象已不存在等永久性失败填它, 任务页据此不给重试

    warnings: list[TaskWarning] = field(default_factory=list)  # (fork) 「完成但有问题」, 见 ``amane/task_warnings.py``
    llm_unreachable: str | None = None  # (fork) 途中翻译 / 模型服务连不上 (``task_issues.run_collecting`` 填)
    llm_fallbacks: str = ""  # (fork) 「改用备用型号 N 次（备用答出 M 次）」 (``task_issues.run_collecting`` 填)
    retry: RetryPlan | None = None  # (fork) 要不要过一会重做没做成的部分 (类型须在 ``transient.NETWORK_RETRY_TYPES``)
    no_retry: bool = False  # (fork) 处理器判过了: 这次不自动重试, 执行器不再按报错文字猜
    keep_followups: bool = False  # (fork) 处理器报的是成功、改判成失败的: 后继任务照建
    postpone: str | None = None  # (fork) 这次什么都没做成也不算失败 (来源暂停中): 执行器把任务原样放回队列, 值是说明
    paused_sites: tuple[str, ...] = ()  # (fork) 因来源暂停没请求成的点名站: 执行器让同站的单站任务暂缓出队
    pause_left: dict[str, float] = field(default_factory=dict)  # (fork) 其中知道还要暂停多少秒的

    def as_dict(self) -> dict | None:
        """结果载荷的唯一落库形状: 以 JSON 模式 dump, 由 `tasks.result` 列的 `json.dumps` 直接写出.

        传 dict 时不做校验, 载荷须自带 JSON 原生值 (与 payload 侧的 `_payload_dict` 对称).
        """
        dumped = None
        if isinstance(self.result, dict):
            dumped = self.result
        elif isinstance(self.result, BaseModel):
            dumped = self.result.model_dump(mode="json")
        if self.llm_fallbacks:  # (fork)
            dumped = {**(dumped or {}), "llm_fallbacks": self.llm_fallbacks}
        return merge_into(dumped, self.warnings)  # (fork)


class TaskHandler[P: BaseModel | dict = dict, R: BaseModel | dict = dict](ABC):
    def __init_subclass__(cls, **kwargs):
        super().__init_subclass__(**kwargs)

    def __init__(self, payload_t: type[P], result_t: type[R]) -> None:
        self.payload_type = payload_t
        self.result_type = result_t

    @abstractmethod
    async def handle(self, payload: P) -> TaskResult[R]: ...

    async def preflight(self, payload: P, created_at: datetime | None) -> TaskResult[R] | None:
        """(fork) 开跑前的检查: 返回结果就当场完成这个任务、不跑 ``handle`` (例: 补抓的站在任务创建之后已经有新的成功结果). 默认不拦."""
        return None

    def failure_result(self, payload: P) -> R | None:
        """异常 / 取消时补交的失败载荷: 任务已攒下的事实不该随异常丢掉.

        默认没有; 有站点事实的 handler 覆写它, 由 worker 在崩溃与取消分支落库.
        """
        return None

    def parse_payload(self, raw: dict) -> P:
        """已是目标类型时原样返回, 不重新校验."""
        if isinstance(raw, self.payload_type):
            return raw
        if issubclass(self.payload_type, BaseModel):
            return self.payload_type.model_validate(raw)  # type: ignore
        raise TypeError(f"Unsupported payload type: {self.payload_type}")

    # --- Progress reporting ---

    _progress_callback: ProgressCallback | None = None

    def set_progress_callback(self, callback: ProgressCallback | None) -> None:
        self._progress_callback = callback

    async def report_progress(self, current: int, total: int, message: str = "") -> None:
        """无回调时静默忽略."""
        if self._progress_callback:
            await self._progress_callback(current, total, message)
