"""和本机翻译模型共用显卡: 翻译优先.

翻译模型几乎占满显存, 转码占着一部分时它会被挤到处理器上运行, 因此两边不同时跑: 模型正在被用 (或刚用过不久) 时转码停下,
轮到转码时先让 Ollama 把空闲的模型卸载. 只看实际的使用, 不看任务队列. 模型的地址不是本机 (用在线服务) 时互不影响.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from ..db.models import TaskStatus, TaskType
from ..llm.local_turn import local_model_turn
from ..sr.gpu_guard import GpuGate, GuardState, HttpOllamaApi, clear_gpu

if TYPE_CHECKING:
    from collections.abc import Callable

    from ..config import HotSettings
    from ..db.repository import Repository
    from ..sr.gpu_guard import OllamaApi

_UPSCALING = (TaskType.UPSCALE, TaskType.POSTER_UPSCALE)
_QUIET_S = 180.0
"""最后一次模型请求过去这么久才轮到转码: 一批任务里两次请求常隔几十秒到几分钟."""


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

    async def _model_wanted(self) -> bool:
        return local_model_turn().wanted(_QUIET_S)

    async def _recomputing_with_model(self) -> bool:
        """允许调模型的重算在运行: 它的请求从子进程发出, 本进程看不到."""
        running = await self._repo.list_tasks(statuses=[TaskStatus.RUNNING], task_types=[TaskType.RECOMPUTE])
        return any(task.payload.get("allow_model_calls") for task in running)

    async def taken(self) -> bool:
        """别的功能要用显卡, 转码该停下."""
        if await self._repo.list_tasks(statuses=[TaskStatus.RUNNING], task_types=_UPSCALING, limit=1):
            return True
        if self._hot().llm.enabled and (await self._model_wanted() or await self._recomputing_with_model()):
            return True
        api = self._ollama()
        if api is None or (models := await api.loaded_models()) is None:
            return False
        return self._gate.recently_used(api, models)  # 本程序以外的使用

    async def claim(self) -> bool:
        """轮到转码: 占下显卡并卸载空闲的翻译模型. 还轮不到时返回假."""
        if await self.taken():
            return False
        turn = local_model_turn()
        if not turn.take():
            return False
        claimed = False
        try:
            if (api := self._ollama()) is None:
                claimed = True
            else:
                outcome = await clear_gpu(api, self._model_wanted, self._gate.recently_used)
                claimed = outcome.state is GuardState.FREE
        finally:
            if not claimed:
                turn.give_back()
        return claimed

    def release(self) -> None:
        """转码停下了, 归还显卡; 可重复调用."""
        local_model_turn().give_back()

    def _ollama(self) -> OllamaApi | None:
        llm = self._hot().llm
        return self._factory(llm.base_url) if llm.enabled else None
