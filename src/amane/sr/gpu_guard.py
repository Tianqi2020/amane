"""批量超分与本地 Ollama 抢显存: 开跑前让 Ollama 把还留在显存里的模型卸载, 有翻译任务排着时就不动手.

只对 Ollama 生效: 用 LLM 设置里的 base URL 探 ``GET /api/ps``, 不是 Ollama (接口不存在或不是预期形状)
一律视为没有可卸载的模型, 即跳过检查.
"""

import asyncio
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from datetime import datetime
from enum import StrEnum
from typing import TYPE_CHECKING, Protocol
from urllib.parse import urlsplit

import httpx2
import structlog

from ..db.models import TaskType

if TYPE_CHECKING:
    from ..config import HotSettings
    from ..db.repository import Repository

logger = structlog.get_logger()

# 不用 LLM 的任务类型. 其余类型在排队 / 运行就算「显存忙」(刮削、重刮、演员资料与推送、分类去重、译名修复、
# 扫描时的 NFO 导入裁决、审核重试等都会调 LLM), 新增的任务类型缺省按忙处理.
_NON_LLM_TASKS = (
    "cleanup",
    "upscale",
    "poster_upscale",
    "scan_invalid",
    "delete",
    "legacy_cleanup",
    "test_mode_undo",
    "discard",
    "discard_restore",
    "r18_import",
    "facet_names_sync",
    "outputs_check",
    "outputs_stale_check",  # (fork) 只读清单 / 第二层 / 主库, 不调模型
    "performer_flag_sync",  # (fork)
    "performer_flag_recompute",  # (fork)
    "compilation_sync",  # (fork)
    "nfo_field_sync",
    "file_marks",  # (fork)
    "cloud115_scan",  # (fork)
    "cloud115_apply",  # (fork)
    "transcode_replace",  # (fork)
    "semantic_benchmark",
)


def llm_task_types() -> list[TaskType]:
    """会用到 LLM 的任务类型 (``_NON_LLM_TASKS`` 之外的全部); 本机翻译服务启停前据此数受影响的任务."""
    return [t for t in TaskType if t.value not in _NON_LLM_TASKS]


_RECENT_USE_SECONDS = 60.0
_ASSUMED_KEEP_ALIVE_SECONDS = 300.0
"""Ollama 默认的 ``keep_alive``: 推断「最近用过」时用 (``/api/ps`` 的 ``expires_at`` 减去它即上次使用时刻)."""

_TIMEOUT = httpx2.Timeout(5.0, connect=3.0)


class OllamaApi(Protocol):
    async def loaded_models(self) -> list[str] | None:
        """当前在显存里的模型名; 不是 Ollama 或连不上返回 None."""
        ...

    async def unload(self, model: str) -> None: ...


class HttpOllamaApi:
    def __init__(self, base_url: str) -> None:
        parts = urlsplit(base_url)
        self._origin = f"{parts.scheme}://{parts.netloc}"
        self.expires: dict[str, datetime] = {}
        """最近一次 ``loaded_models`` 里各模型的 ``expires_at`` (有的话)."""

    async def loaded_models(self) -> list[str] | None:
        try:
            # 本机 / 局域网服务, 不走代理.
            async with httpx2.AsyncClient(timeout=_TIMEOUT, trust_env=False) as client:
                resp = await client.get(f"{self._origin}/api/ps")
            data = resp.json() if resp.status_code == 200 else None
        except httpx2.HTTPError, ValueError:
            return None
        models = data.get("models") if isinstance(data, dict) else None
        if not isinstance(models, list):
            return None
        self.expires = {}
        names: list[str] = []
        for m in models:
            if not isinstance(m, dict) or not (m.get("name") or m.get("model")):
                continue
            name = str(m.get("name") or m.get("model"))
            names.append(name)
            raw = m.get("expires_at")
            if isinstance(raw, str):
                try:
                    stamp = datetime.fromisoformat(raw)
                except ValueError:
                    continue
                if stamp.tzinfo is not None:
                    self.expires[name] = stamp
        return names

    async def unload(self, model: str) -> None:
        async with httpx2.AsyncClient(timeout=_TIMEOUT, trust_env=False) as client:
            await client.post(f"{self._origin}/api/generate", json={"model": model, "keep_alive": 0})


class GuardState(StrEnum):
    FREE = "free"
    """显存可用 (没有模型, 或已卸载)."""
    BUSY = "busy"
    """有模型在显存里, 而有会调 LLM 的任务排着 / 在跑, 或模型刚被用过: 不动它."""


@dataclass
class GuardOutcome:
    state: GuardState
    unloaded: list[str] = field(default_factory=list)


async def clear_gpu(
    api: OllamaApi,
    translation_busy: Callable[[], Awaitable[bool]],
    recently_used: Callable[[OllamaApi, list[str]], bool] = lambda _api, _models: False,
) -> GuardOutcome:
    models = await api.loaded_models()
    if not models:
        return GuardOutcome(GuardState.FREE)
    if await translation_busy() or recently_used(api, models):
        return GuardOutcome(GuardState.BUSY)
    unloaded: list[str] = []
    for model in models:
        try:
            await api.unload(model)
        except (httpx2.HTTPError, OSError) as exc:
            logger.warning("ollama unload failed", model=model, error=str(exc))
            return GuardOutcome(GuardState.BUSY, unloaded)
        unloaded.append(model)
    logger.info("ollama models unloaded before upscaling", models=unloaded)
    return GuardOutcome(GuardState.FREE, unloaded)


class GpuGate:
    """批量超分类任务开跑前 / 每张之前过一遍: 显存可用才往下做.

    只对 Ollama 且 ``llm.enabled`` 时生效. 有模型留在显存里: 没有排队 / 运行中的 LLM 类任务 (见 ``_NON_LLM_TASKS``
    之外的全部类型) 且模型 60 秒内没被用过就卸载; 否则等到截止时刻.
    worker 并发只有 1 时不等 (等就是空占唯一的 worker, 排在后面的翻译任务永远轮不到), 直接停, 留给下次.
    """

    def __init__(
        self,
        config: HotSettings,
        repo: Repository,
        *,
        ollama_factory: Callable[[str], OllamaApi] = HttpOllamaApi,
        clock: Callable[[], datetime] = lambda: datetime.now().astimezone(),
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
        poll_seconds: float = 60.0,
    ) -> None:
        self._config = config
        self._repo = repo
        self._factory = ollama_factory
        self._clock = clock
        self._sleep = sleep
        self._poll = poll_seconds
        self._last_expiry: dict[str, datetime] = {}

    async def translation_busy(self) -> bool:
        """有 (不在 ``_NON_LLM_TASKS`` 里的) 任务排队或在跑."""
        from ..db.models import TaskStatus

        tasks = await self._repo.list_tasks(
            statuses=[TaskStatus.QUEUED, TaskStatus.RUNNING], task_types=llm_task_types(), limit=1
        )
        return bool(tasks)

    def recently_used(self, api: OllamaApi, models: list[str]) -> bool:
        """某个已加载的模型 60 秒内被用过. 依据 ``/api/ps`` 的 ``expires_at``: 默认 ``keep_alive`` 下每次使用都把它
        续到 "现在 + keep_alive", 所以离到期还有 (keep_alive - 60 秒) 以上就是刚用过; 另外 ``expires_at`` 比上次观察
        到的更晚也说明其间被用过 (自定义 ``keep_alive`` 时靠这条). 不是 Ollama 或没给 ``expires_at`` 时恒为假."""
        expires = getattr(api, "expires", None)
        if not isinstance(expires, dict):
            return False
        now = self._clock()
        used = False
        for name in models:
            stamp = expires.get(name)
            if stamp is None:
                continue
            remaining = (stamp - now).total_seconds()
            if _ASSUMED_KEEP_ALIVE_SECONDS - _RECENT_USE_SECONDS <= remaining <= _ASSUMED_KEEP_ALIVE_SECONDS + 5:
                used = True
            previous = self._last_expiry.get(name)
            if previous is not None and stamp > previous:
                used = True
            self._last_expiry[name] = stamp
        return used

    async def wait(self, deadline: datetime | None, unloaded: list[str]) -> str | None:
        """None = 可以继续; 否则是该停下的原因 ``"gpu_busy"`` / ``"deadline"``."""
        llm = self._config.llm
        if not llm.enabled:
            return None
        api = self._factory(llm.base_url)
        while True:
            outcome = await clear_gpu(api, self.translation_busy, self.recently_used)
            unloaded.extend(m for m in outcome.unloaded if m not in unloaded)
            if outcome.state is GuardState.FREE:
                return None
            if self._config.worker.concurrency <= 1:
                return "gpu_busy"
            if deadline is None:
                return "gpu_busy"
            if self._clock() >= deadline:
                return "deadline"
            await self._sleep(self._poll)
