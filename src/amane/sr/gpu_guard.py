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

if TYPE_CHECKING:
    from ..config import HotSettings
    from ..db.repository import Repository

logger = structlog.get_logger()

_TRANSLATING_TASKS = ("scrape", "rescrape", "actor_scrape")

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
        return [
            str(m.get("name") or m.get("model"))
            for m in models
            if isinstance(m, dict) and (m.get("name") or m.get("model"))
        ]

    async def unload(self, model: str) -> None:
        async with httpx2.AsyncClient(timeout=_TIMEOUT, trust_env=False) as client:
            await client.post(f"{self._origin}/api/generate", json={"model": model, "keep_alive": 0})


class GuardState(StrEnum):
    FREE = "free"
    """显存可用 (没有模型, 或已卸载)."""
    BUSY = "busy"
    """有模型在显存里, 而排着会触发翻译的任务: 不动它."""


@dataclass
class GuardOutcome:
    state: GuardState
    unloaded: list[str] = field(default_factory=list)


async def clear_gpu(api: OllamaApi, translation_busy: Callable[[], Awaitable[bool]]) -> GuardOutcome:
    models = await api.loaded_models()
    if not models:
        return GuardOutcome(GuardState.FREE)
    if await translation_busy():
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

    只对 Ollama 且 ``llm.enabled`` 时生效. 有模型留在显存里: 没有排队 / 运行中的翻译类任务就卸载; 有就等到截止时刻.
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

    async def translation_busy(self) -> bool:
        from ..db.models import TaskStatus, TaskType

        tasks = await self._repo.list_tasks(
            statuses=[TaskStatus.QUEUED, TaskStatus.RUNNING],
            task_types=[TaskType(t) for t in _TRANSLATING_TASKS],
            limit=1,
        )
        return bool(tasks)

    async def wait(self, deadline: datetime | None, unloaded: list[str]) -> str | None:
        """None = 可以继续; 否则是该停下的原因 ``"gpu_busy"`` / ``"deadline"``."""
        llm = self._config.llm
        if not llm.enabled:
            return None
        api = self._factory(llm.base_url)
        while True:
            outcome = await clear_gpu(api, self.translation_busy)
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
