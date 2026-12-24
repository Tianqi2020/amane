"""和本机翻译模型共用显卡: 翻译优先.

翻译模型几乎占满显存, 转码占着一部分时它会被挤到处理器上运行, 因此两边不同时跑: 有会用到翻译模型的任务在排队或在运行时转码停下,
轮到转码时先让 Ollama 把空闲的模型卸载. 模型的地址不是 Ollama (用在线服务) 时互不影响.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from ..db.models import TaskStatus, TaskType
from ..llm.availability import translation_gate
from ..sr.gpu_guard import GpuGate, GuardState, HttpOllamaApi, clear_gpu, llm_task_types

if TYPE_CHECKING:
    from collections.abc import Callable

    from ..config import HotSettings
    from ..db.repository import Repository
    from ..sr.gpu_guard import OllamaApi

_UPSCALING = (TaskType.UPSCALE, TaskType.POSTER_UPSCALE)


class GpuTurn:
    def __init__(
        self,
        repo: Repository,
        hot: Callable[[], HotSettings],
        *,
        ollama_factory: Callable[[str], OllamaApi] = HttpOllamaApi,
    ) -> None:
        self._repo = repo
        self._hot = hot
        self._factory = ollama_factory
        self._gate = GpuGate(hot(), repo)
        """只用它记着的「最近用过」."""
        self.worker_paused: Callable[[], bool] = lambda: False
        """任务是不是暂停着, 启动时接上 (``app/bootstrap.py``). 暂停时排队的任务轮不到, 不必让."""

    async def _tasks_need_it(self) -> bool:
        """有会用到翻译模型的任务在运行, 或排着队并且轮得到."""
        users = llm_task_types()
        if await self._repo.list_tasks(statuses=[TaskStatus.RUNNING], task_types=users, limit=1):
            return True
        if self.worker_paused():
            return False
        held = {*self._hot().worker.held_types, *translation_gate().held_task_types()}
        return bool(await self._repo.queued_types([item for item in TaskType if item not in users or item in held]))

    async def taken(self) -> bool:
        """别的功能要用显卡, 转码该停下."""
        if await self._repo.list_tasks(statuses=[TaskStatus.RUNNING], task_types=_UPSCALING, limit=1):
            return True
        api = self._ollama()
        if api is None or (models := await api.loaded_models()) is None:
            return False
        return await self._tasks_need_it() or self._gate.recently_used(api, models)

    async def claim(self) -> bool:
        """轮到转码: 卸载空闲的翻译模型. 还轮不到时返回假."""
        if await self.taken():
            return False
        if (api := self._ollama()) is None:
            return True
        outcome = await clear_gpu(api, self._tasks_need_it, self._gate.recently_used)
        return outcome.state is GuardState.FREE

    def _ollama(self) -> OllamaApi | None:
        llm = self._hot().llm
        return self._factory(llm.base_url) if llm.enabled else None
