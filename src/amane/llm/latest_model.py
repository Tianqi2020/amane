"""(fork) 设置里写 ``claude-<档>-latest`` 时用的模型: 请求前查 Anthropic 的型号列表, 换成这一档里版本最高的型号.
``claude-<档>-previous`` (备用型号用的「上一版」) 同理, 两者可共用一份列表 (``ModelCatalog``).

查列表失败 (断网、第三方接口没有这个地址) 不影响请求: 沿用上次查到的, 一次都没查到就用 ``KNOWN_LATEST`` / ``KNOWN_VERSIONS``.
本机 Claude Code 方式不经过这里, 见 ``claude_cli.py``.
"""

from __future__ import annotations

import asyncio
import time
from contextlib import asynccontextmanager
from typing import TYPE_CHECKING, Any

import structlog
from anthropic import AsyncAnthropic
from pydantic_ai.models.anthropic import AnthropicModel
from pydantic_ai.models.wrapper import WrapperModel

from ..utils.claude_models import KNOWN_VERSIONS, newest_version, previous_version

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
    return newest_version(line, ids)


class ModelCatalog:
    """(fork) 一个接口地址上可用的型号列表: 查到的留用 6 小时, 失败 10 分钟后再试, 失败时沿用上次查到的.

    同一组凭据的「最新」与「上一版」两个模型传同一个对象, 共用一次查询.
    """

    def __init__(self) -> None:
        self._ids: list[str] = []
        self._next_check = 0.0
        self._lock = asyncio.Lock()

    async def ids(self, provider: AnthropicProvider) -> list[str]:
        """这个账号能用的型号; 一次都没查到时为空."""
        if time.monotonic() < self._next_check:
            return self._ids
        async with self._lock:
            if time.monotonic() < self._next_check:
                return self._ids
            try:
                found = await self._list_ids(provider)
            except Exception as e:
                # 第三方兼容接口的答复什么形状都可能有, 查不到只影响型号新旧, 不该让请求失败.
                self._next_check = time.monotonic() + _RETRY_INTERVAL_S
                logger.warning("claude model list lookup failed", error=str(e))
                return self._ids
            self._next_check = time.monotonic() + _CHECK_INTERVAL_S
            self._ids = found
            return found

    @staticmethod
    async def _list_ids(provider: AnthropicProvider) -> list[str]:
        client = provider.client
        # 云厂商的客户端没有型号列表 (Foundry 的 models 是 None); build_model 不会给出这种.
        models = client.models if isinstance(client, AsyncAnthropic) else None
        if models is None:
            return []
        return [info.id async for info in models.list(timeout=_LOOKUP_TIMEOUT_S)]


class NoPreviousModelError(Exception):
    """(fork) 这一档找不到比现在低的版本: 没有备用可用, 请求没有发出."""


class _ResolvingClaudeModel(WrapperModel):
    """请求前按型号列表决定 ``wrapped`` 用哪个型号."""

    def __init__(self, initial: str, provider: AnthropicProvider, catalog: ModelCatalog | None) -> None:
        super().__init__(AnthropicModel(initial, provider=provider))
        self._anthropic = provider
        self._catalog = catalog or ModelCatalog()

    def _use(self, name: str, event: str) -> None:
        if name != self.model_name:
            logger.info(event, model=name, previous=self.model_name)
            self.wrapped = AnthropicModel(name, provider=self._anthropic)

    async def _refresh(self) -> None:
        raise NotImplementedError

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


class LatestClaudeModel(_ResolvingClaudeModel):
    """每次请求前确认 ``wrapped`` 是这一档的最新型号."""

    def __init__(self, line: str, provider: AnthropicProvider, catalog: ModelCatalog | None = None) -> None:
        super().__init__(KNOWN_LATEST[line], provider, catalog)
        self._line = line
        self._warned = False

    async def _refresh(self) -> None:
        ids = await self._catalog.ids(self._anthropic)
        newest = newest_of(self._line, ids)
        if newest is not None:
            self._use(newest, "claude latest model resolved")
        elif ids and not self._warned:
            self._warned = True
            logger.warning("no claude model of this line in the list", line=self._line, using=self.model_name)


class PreviousClaudeModel(_ResolvingClaudeModel):
    """(fork) ``claude-<档>-previous``: 比 ``of`` (没给时为这一档现在最新版) 版本低的最高一个型号.

    列表里有这一档时只在列表里找 (这个账号能用的), 否则在 ``KNOWN_VERSIONS`` 里找.
    调用方先 ``resolve()``: 返回 None 就是没有备用; 直接请求会抛 ``NoPreviousModelError``.
    """

    def __init__(
        self, line: str, provider: AnthropicProvider, catalog: ModelCatalog | None = None, *, of: str | None = None
    ) -> None:
        base = of or KNOWN_LATEST[line]
        super().__init__(previous_version(base, KNOWN_VERSIONS[line]) or base, provider, catalog)
        self._line = line
        self._of = of

    async def resolve(self) -> str | None:
        """现在的上一版型号名 (同时换上它); 没有比现在低的版本返回 None."""
        ids = await self._catalog.ids(self._anthropic)
        newest = newest_of(self._line, ids)
        current = self._of or newest or KNOWN_LATEST[self._line]
        previous = previous_version(current, ids if newest is not None else KNOWN_VERSIONS[self._line])
        if previous is not None:
            self._use(previous, "claude previous model resolved")
        return previous

    async def _refresh(self) -> None:
        if await self.resolve() is None:
            raise NoPreviousModelError(f"no claude {self._line} model older than the current one")
