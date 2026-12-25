"""(fork) 超时不交给 SDK 重试的 OpenAI / Anthropic 客户端 (用户 12-09: 超时只重试一次).

SDK 默认对超时与 429 / 5xx / 连接错误各重试 2 次, 翻译器外层又重试一次, 一次超时实际发 6 次请求. 这里只关掉 SDK 对超时的
重试 (由翻译器那一次承担, 共 2 次请求), 429 / 5xx / 连接错误的退避重试照旧.

两家 SDK 都没有「按错误类型关重试」的公开开关, 只能覆盖内部方法; ``tests/llm/test_timeout_retry.py`` 经假传输层数请求次数,
SDK 升级改了内部结构时会失败.
"""

from __future__ import annotations

from typing import Any, override

import anthropic
import httpx2
import openai

__all__ = ["NoTimeoutRetryAnthropic", "NoTimeoutRetryOpenAI"]


class NoTimeoutRetryOpenAI(openai.AsyncOpenAI):
    @override
    async def _send_request(self, request: httpx2.Request, *, stream: bool, **kwargs: Any) -> httpx2.Response:
        try:
            return await super()._send_request(request, stream=stream, **kwargs)
        except httpx2.TimeoutException as err:
            # 在这里先换成 SDK 自己的错误类型: 重试循环对它原样抛出.
            raise openai.APITimeoutError(request=request) from err


class NoTimeoutRetryAnthropic(anthropic.AsyncAnthropic):
    @override
    def _should_retry_exception(self, err: BaseException) -> tuple[bool, httpx2.Response | None]:
        if isinstance(err, anthropic.APITimeoutError):
            return False, None
        return super()._should_retry_exception(err)
