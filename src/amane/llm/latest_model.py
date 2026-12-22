"""(fork) 设置里写 ``claude-<档>-latest`` 时用的模型: 请求前查 Anthropic 的型号列表, 换成这一档里版本最高的型号.

查列表失败 (断网、第三方接口没有这个地址) 不影响请求: 沿用上次查到的, 一次都没查到就用 ``KNOWN_LATEST``.
本机 Claude Code 方式不经过这里, 见 ``claude_cli.py``.
"""

from __future__ import annotations

import asyncio
import re
import time
from contextlib import asynccontextmanager
from typing import TYPE_CHECKING, Any

import structlog
from anthropic import AsyncAnthropic
from pydantic_ai.models.anthropic import AnthropicModel
from pydantic_ai.models.wrapper import WrapperModel

if TYPE_CHECKING:
    from collections.abc import AsyncGenerator, Iterable

    from pydantic_ai import RunContext
    from pydantic_ai.messages import ModelMessage, ModelResponse
    from pydantic_ai.models import ModelRequestParameters, StreamedResponse
    from pydantic_ai.providers.anthropic import AnthropicProvider
    from pydantic_ai.settings import ModelSettings

logger = structlog.get_logger()

KNOWN_LATEST = {
    "opus": "claude-opus-5-6",
    "sonnet": "claude-sonnet-5-6",
    "haiku": "claude-haiku-5-5",
    "fable": "claude-fable-5-2",
}
"""查不到型号列表时用的型号; 键与 ``utils/claude_models.py::CLAUDE_LINES`` 一致."""

_CHECK_INTERVAL_S = 6 * 3600.0
_RETRY_INTERVAL_S = 600.0
_LOOKUP_TIMEOUT_S = 15.0


def newest_of(line: str, ids: Iterable[str]) -> str | None:
    """``ids`` 里这一档版本最高的正式型号; 同版本取不带日期的写法. 带其它后缀的 (``-fast``、``-preview``) 不算."""
    pattern = re.compile(rf"claude-{line}-(\d{{1,2}}(?:-\d{{1,2}})*)(-\d{{8}})?")
    best: tuple[tuple[int, ...], bool, str] | None = None
    for name in ids:
        hit = pattern.fullmatch(name)
        if hit is None:
            continue
        candidate = (tuple(int(part) for part in hit.group(1).split("-")), hit.group(2) is None, name)
        if best is None or candidate > best:
            best = candidate
    return best[2] if best else None


class LatestClaudeModel(WrapperModel):
    """每次请求前确认 ``wrapped`` 是这一档的最新型号; 查列表的结果留用 6 小时, 失败 10 分钟后再试."""

    def __init__(self, line: str, provider: AnthropicProvider) -> None:
        super().__init__(AnthropicModel(KNOWN_LATEST[line], provider=provider))
        self._line = line
        self._anthropic = provider
        self._next_check = 0.0
        self._lookup_lock = asyncio.Lock()

    async def _list_ids(self) -> list[str]:
        client = self._anthropic.client
        # 云厂商的客户端没有型号列表 (Foundry 的 models 是 None); build_model 不会给出这种.
        models = client.models if isinstance(client, AsyncAnthropic) else None
        if models is None:
            return []
        return [info.id async for info in models.list(timeout=_LOOKUP_TIMEOUT_S)]

    async def _refresh(self) -> None:
        if time.monotonic() < self._next_check:
            return
        async with self._lookup_lock:
            if time.monotonic() < self._next_check:
                return
            try:
                ids = await self._list_ids()
            except Exception as e:
                # 第三方兼容接口的答复什么形状都可能有, 查不到只影响型号新旧, 不该让请求失败.
                self._next_check = time.monotonic() + _RETRY_INTERVAL_S
                logger.warning("claude model list lookup failed", line=self._line, using=self.model_name, error=str(e))
                return
            self._next_check = time.monotonic() + _CHECK_INTERVAL_S
            newest = newest_of(self._line, ids)
            if newest is None:
                logger.warning("no claude model of this line in the list", line=self._line, using=self.model_name)
            elif newest != self.model_name:
                logger.info("claude latest model resolved", line=self._line, model=newest, previous=self.model_name)
                self.wrapped = AnthropicModel(newest, provider=self._anthropic)

    async def request(
        self,
        messages: list[ModelMessage],
        model_settings: ModelSettings | None,
        model_request_parameters: ModelRequestParameters,
    ) -> ModelResponse:
        await self._refresh()
        return await super().request(messages, model_settings, model_request_parameters)

    @asynccontextmanager
    async def request_stream(
        self,
        messages: list[ModelMessage],
        model_settings: ModelSettings | None,
        model_request_parameters: ModelRequestParameters,
        run_context: RunContext[Any] | None = None,
    ) -> AsyncGenerator[StreamedResponse]:
        await self._refresh()
        async with super().request_stream(
            messages, model_settings, model_request_parameters, run_context
        ) as response_stream:
            yield response_stream
