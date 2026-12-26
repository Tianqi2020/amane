"""(fork) 翻译超时最多发 2 次请求 (用户 12-09: 超时只重试一次); 429 / 5xx 的退避重试照旧. 经假传输层数请求次数, 不触网."""

from collections.abc import Callable

import httpx2
import pytest

from amane.enums import ApiType, Language, MetadataField
from amane.llm import build_translator
from amane.llm import translator as translator_module

_API_TYPES = [ApiType.CHAT, ApiType.RESPONSE, ApiType.ANTHROPIC]


async def _requests(
    monkeypatch: pytest.MonkeyPatch, api_type: ApiType, handler: Callable[[httpx2.Request], httpx2.Response]
) -> int:
    """翻译一次, 返回实际发出的请求数."""
    seen: list[httpx2.Request] = []

    def count(request: httpx2.Request) -> httpx2.Response:
        seen.append(request)
        return handler(request)

    client = httpx2.AsyncClient(transport=httpx2.MockTransport(count))
    monkeypatch.setattr(translator_module, "llm_http_client", lambda *args, **kwargs: client)
    translator = build_translator(
        enabled=True,
        api_type=api_type,
        api_key="test-key",
        base_url="https://api.example/v1",
        model="test-model",
        rate_limit=100.0,
    )
    assert translator is not None
    async with client:
        assert await translator.translate("Hello", Language.ZH_CN, MetadataField.PLOT) is None
    return len(seen)


@pytest.mark.asyncio
@pytest.mark.parametrize("api_type", _API_TYPES)
async def test_timeout_is_requested_twice(monkeypatch: pytest.MonkeyPatch, api_type: ApiType) -> None:
    def time_out(request: httpx2.Request) -> httpx2.Response:
        raise httpx2.ReadTimeout("timed out", request=request)

    assert await _requests(monkeypatch, api_type, time_out) == 2


@pytest.mark.asyncio
@pytest.mark.parametrize("api_type", _API_TYPES)
@pytest.mark.parametrize("status", [429, 503])
async def test_status_errors_keep_sdk_backoff(monkeypatch: pytest.MonkeyPatch, api_type: ApiType, status: int) -> None:
    def fail(request: httpx2.Request) -> httpx2.Response:
        return httpx2.Response(status, headers={"retry-after-ms": "1"}, json={"error": {"message": "busy"}})

    # SDK 3 次 (1 + 重试 2) × 翻译器 2 次.
    assert await _requests(monkeypatch, api_type, fail) == 6
