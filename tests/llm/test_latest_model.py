"""``claude-<档>-latest``: 接口方式查型号列表换成最新型号, 本机 Claude Code 方式换成它的别名."""

import json
from collections.abc import Callable

import httpx2
import pytest
from pydantic_ai.direct import model_request
from pydantic_ai.messages import ModelRequest, UserPromptPart
from pydantic_ai.models.anthropic import AnthropicModel

from amane.enums import ApiType
from amane.llm import build_model
from amane.llm.claude_cli import ClaudeCliClient
from amane.llm.latest_model import (
    KNOWN_LATEST,
    LatestClaudeModel,
    ModelCatalog,
    NoPreviousModelError,
    PreviousClaudeModel,
    newest_of,
)
from amane.utils.claude_models import CLAUDE_LINES, KNOWN_VERSIONS

_ENDPOINT = "https://api.example"


def _listing(*ids: str) -> httpx2.Response:
    data = [
        {"type": "model", "id": name, "display_name": name, "created_at": "2026-01-01T00:00:00Z", "lifecycle": "active"}
        for name in ids
    ]
    return httpx2.Response(200, json={"data": data, "has_more": False, "first_id": None, "last_id": None})


class _Server:
    """假的 Anthropic 接口: 记下每次请求用的型号与查列表的次数."""

    def __init__(self, listing: Callable[[], httpx2.Response]) -> None:
        self.listing = listing
        self.lookups = 0
        self.models: list[str] = []

    def __call__(self, request: httpx2.Request) -> httpx2.Response:
        if request.url.path.endswith("/models"):
            self.lookups += 1
            return self.listing()
        self.models.append(json.loads(request.content)["model"])
        return httpx2.Response(
            200,
            json={
                "id": "msg_1",
                "type": "message",
                "role": "assistant",
                "model": self.models[-1],
                "content": [{"type": "text", "text": "OK"}],
                "stop_reason": "end_turn",
                "stop_sequence": None,
                "usage": {"input_tokens": 1, "output_tokens": 1},
            },
        )


async def _ask(server: _Server, model: str, times: int = 1) -> None:
    async with httpx2.AsyncClient(transport=httpx2.MockTransport(server)) as client:
        built = build_model(ApiType.ANTHROPIC, base_url=_ENDPOINT, api_key="k", model=model, http_client=client)
        for _ in range(times):
            # 写明 max_tokens 才走一次性答复: 默认值大时 SDK 会改用流式, 假接口不支持.
            await model_request(built, [ModelRequest(parts=[UserPromptPart("hi")])], model_settings={"max_tokens": 64})


@pytest.mark.parametrize(
    ("ids", "expected"),
    [
        (["claude-opus-5-5", "claude-opus-5-6", "claude-opus-5", "claude-sonnet-9-9"], "claude-opus-5-6"),
        (["claude-opus-4-5-20251101", "claude-opus-4-20250514"], "claude-opus-4-5-20251101"),
        (["claude-opus-6-20270101", "claude-opus-6"], "claude-opus-6"),
        (["claude-opus-5-10", "claude-opus-5-9"], "claude-opus-5-10"),
        (["claude-opus-7-fast", "claude-opus-7-preview", "claude-opus-5-6"], "claude-opus-5-6"),
        (["claude-sonnet-5-6", "gpt-6"], None),
        ([], None),
    ],
)
def test_newest_of(ids: list[str], expected: str | None) -> None:
    assert newest_of("opus", ids) == expected


def test_every_line_has_a_known_model() -> None:
    assert set(KNOWN_LATEST) == set(CLAUDE_LINES)
    assert all(newest_of(line, [name]) == name for line, name in KNOWN_LATEST.items())


@pytest.mark.asyncio
async def test_latest_is_resolved_once_and_sent_as_a_real_model() -> None:
    server = _Server(lambda: _listing("claude-opus-5-6", "claude-opus-6-1", "claude-sonnet-7"))
    await _ask(server, "claude-opus-latest", times=2)
    assert server.models == ["claude-opus-6-1", "claude-opus-6-1"]
    assert server.lookups == 1


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "listing",
    [
        lambda: httpx2.Response(404, json={"error": {"type": "not_found_error", "message": "no"}}),
        lambda: httpx2.Response(200, text="<html></html>"),
        lambda: _listing("other-model"),
    ],
    ids=["没有这个地址", "答复不是 JSON", "列表里没有这一档"],
)
async def test_lookup_failure_falls_back_and_does_not_break_the_request(
    listing: Callable[[], httpx2.Response],
) -> None:
    server = _Server(listing)
    await _ask(server, "claude-haiku-latest", times=2)
    assert server.models == [KNOWN_LATEST["haiku"]] * 2
    assert server.lookups == 1


@pytest.mark.asyncio
async def test_exact_model_is_sent_as_is_without_lookup() -> None:
    server = _Server(lambda: _listing("claude-opus-6-1"))
    await _ask(server, "claude-opus-5-5")
    assert (server.models, server.lookups) == (["claude-opus-5-5"], 0)


def test_only_anthropic_endpoints_get_the_resolver() -> None:
    def build(api_type: ApiType, model: str) -> object:
        return build_model(api_type, base_url=_ENDPOINT, api_key="k", model=model)

    assert isinstance(build(ApiType.ANTHROPIC, "claude-opus-latest"), LatestClaudeModel)
    assert isinstance(build(ApiType.ANTHROPIC, "claude-opus-5-6"), AnthropicModel)
    assert not isinstance(build(ApiType.CHAT, "claude-opus-latest"), LatestClaudeModel)


@pytest.mark.parametrize(
    ("model", "expected"),
    [("claude-opus-latest", "opus"), ("claude-opus-5-5", "claude-opus-5-5"), ("opus", "opus"), ("", None)],
)
def test_cli_gets_its_own_alias(model: str, expected: str | None) -> None:
    args = ClaudeCliClient(model=model)._args("claude", "sys")
    assert (args[args.index("--model") + 1] if "--model" in args else None) == expected


@pytest.mark.parametrize("line", CLAUDE_LINES)
def test_known_latest_is_the_newest_known_version(line: str) -> None:
    assert newest_of(line, KNOWN_VERSIONS[line]) == KNOWN_LATEST[line]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("listing", "of", "expected"),
    [
        (lambda: _listing("claude-opus-5-6", "claude-opus-6-1", "claude-opus-5-5"), None, "claude-opus-5-6"),
        (
            lambda: _listing("claude-opus-5-6", "claude-opus-5-5-20260101", "claude-opus-5-5-fast"),
            None,
            "claude-opus-5-5-20260101",
        ),
        (lambda: _listing("claude-opus-5-6", "claude-opus-5"), "claude-opus-5-6", "claude-opus-5"),
        (lambda: httpx2.Response(404, json={}), None, "claude-opus-5-5"),
        (lambda: _listing("other-model"), "claude-opus-5-5", "claude-opus-5"),
    ],
    ids=["列表里的上一版", "带日期的, 不算 fast", "比指定型号旧", "查不到列表用已知版本", "列表里没有这一档"],
)
async def test_previous_model(listing: Callable[[], httpx2.Response], of: str | None, expected: str) -> None:
    server = _Server(listing)
    async with httpx2.AsyncClient(transport=httpx2.MockTransport(server)) as client:
        built = build_model(
            ApiType.ANTHROPIC,
            base_url=_ENDPOINT,
            api_key="k",
            model="claude-opus-previous",
            http_client=client,
            previous_of=of,
        )
        await model_request(built, [ModelRequest(parts=[UserPromptPart("hi")])], model_settings={"max_tokens": 64})
    assert server.models == [expected]


@pytest.mark.asyncio
async def test_no_previous_model_sends_nothing() -> None:
    server = _Server(lambda: _listing("claude-haiku-5-5"))
    async with httpx2.AsyncClient(transport=httpx2.MockTransport(server)) as client:
        built = build_model(
            ApiType.ANTHROPIC, base_url=_ENDPOINT, api_key="k", model="claude-haiku-previous", http_client=client
        )
        assert isinstance(built, PreviousClaudeModel)
        assert await built.resolve() is None
        with pytest.raises(NoPreviousModelError):
            await model_request(built, [ModelRequest(parts=[UserPromptPart("hi")])])
    assert server.models == []


@pytest.mark.asyncio
async def test_latest_and_previous_share_one_listing() -> None:
    server = _Server(lambda: _listing("claude-opus-6", "claude-opus-5-6"))
    catalog = ModelCatalog()
    async with httpx2.AsyncClient(transport=httpx2.MockTransport(server)) as client:
        for name in ("claude-opus-latest", "claude-opus-previous"):
            built = build_model(
                ApiType.ANTHROPIC, base_url=_ENDPOINT, api_key="k", model=name, http_client=client, catalog=catalog
            )
            await model_request(built, [ModelRequest(parts=[UserPromptPart("hi")])], model_settings={"max_tokens": 64})
    assert (server.models, server.lookups) == (["claude-opus-6", "claude-opus-5-6"], 1)
