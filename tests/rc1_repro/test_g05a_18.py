"""RC1 G05a-18: 智能体回合出错只进会话页面、不写日志, 异常文字原样发给页面 (可能带密钥).

前提: 模型服务报错时把请求里的密钥回显在错误文字里 (中转站、自建网关常见); 该密钥是设置里配置的, 已登记到 ``secret_scrub``.
两条断言: 回合出错要留一条日志; 发给页面与落盘的错误文字里不含已登记的密钥.
"""

# ruff: noqa: F811 (pytest 夹具按名字从 tests/api/conftest 引进来)
from __future__ import annotations

import json
import logging
from collections.abc import AsyncIterator
from typing import TYPE_CHECKING

import pytest
from pydantic_ai.messages import ModelMessage
from pydantic_ai.models.function import AgentInfo
from structlog.testing import capture_logs

from amane.secret_scrub import register_secrets
from tests.api.conftest import app, client  # noqa: F401
from tests.api.test_agent_agui import _install_agent, _run, _user, service_of

if TYPE_CHECKING:
    from fastapi import FastAPI
    from httpx2 import AsyncClient

SECRET = "sk-test-RC1-0123456789abcdef"


async def _failing_turn(app: FastAPI, client: AsyncClient) -> tuple[str, str]:
    service = await service_of(app, client)
    session = await service.create_session(title="boom")
    assert session.id is not None

    async def boom(messages: list[ModelMessage], info: AgentInfo) -> AsyncIterator[str]:
        raise RuntimeError(f"401 Incorrect API key provided: {SECRET}")
        yield ""

    _install_agent(service, boom)
    register_secrets({"llm": {"api_key": SECRET}})
    events = await _run(client, session.id, [_user("在吗")])
    assert any(e["type"] == "RUN_ERROR" for e in events), events
    rows = "".join(row.model_dump_json() for row in service.store_for(session.id).read_events())
    return json.dumps(events, ensure_ascii=False), rows


@pytest.mark.asyncio
async def test_a_failed_agent_turn_is_written_to_the_log(
    app: FastAPI, client: AsyncClient, caplog: pytest.LogCaptureFixture
) -> None:
    await service_of(app, client)
    with caplog.at_level(logging.WARNING), capture_logs() as logs:
        await _failing_turn(app, client)
    # 机器忙时的「event loop blocked / resumed」告警与本条无关, 不算
    noted = [
        e
        for e in logs
        if e.get("log_level") in {"warning", "error", "critical"} and not e["event"].startswith("event loop")
    ]
    stdlib = [
        r.getMessage() for r in caplog.records if r.levelno >= logging.WARNING and "event loop " not in r.getMessage()
    ]
    assert noted or stdlib, "回合失败了, 日志里一条告警都没有"


@pytest.mark.asyncio
async def test_the_error_text_shown_to_the_page_has_secrets_masked(app: FastAPI, client: AsyncClient) -> None:
    events, rows = await _failing_turn(app, client)
    assert SECRET not in events, "密钥出现在发给页面的事件里"
    assert SECRET not in rows, "密钥出现在落盘的会话记录里"
