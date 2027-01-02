"""(fork) Q375 (G-03a 范围): 经 solver 的表单 POST 也查整站暂停; 非法前缀正则写日志; 没人用的成员删掉; 各站时长解析只有一份."""

from __future__ import annotations

import ast
from collections import Counter
from pathlib import Path
from unittest.mock import AsyncMock

import pytest
from structlog.testing import capture_logs

from amane.crawlers import number_routing
from amane.crawlers.http import HttpClient
from amane.net.errors import SourceError
from amane.net.proxy_pool import ExitRouter

SRC = Path(__file__).parents[2] / "src" / "amane" / "crawlers"


class _Halted(ExitRouter):
    def __init__(self) -> None:
        pass

    def halted_for(self, host: str | None) -> float:
        return 60.0


@pytest.mark.asyncio
async def test_q375_solver_form_post_respects_a_halted_host() -> None:
    web, browser = AsyncMock(), AsyncMock()
    web.exit_router = _Halted()
    browser.post_form.return_value.body = ""
    client = HttpClient(web=web, browser=browser)
    sent = False
    try:
        await client.post_form_via_solver("https://example.invalid/form", data={"a": "b"})
        sent = True
    except SourceError:
        pass
    except Exception:  # 别的失败不算数: 下面照样要求没发出
        sent = True
    assert not sent and not browser.post_form.called


def test_q375_invalid_prefix_regex_is_logged() -> None:
    number_routing._compile.cache_clear()
    with capture_logs() as logs:
        assert not number_routing.matches("ABC-1", (), ["re:("])
    assert any(entry["log_level"] == "warning" for entry in logs), logs


def test_q375_unused_member_is_gone() -> None:
    assert not hasattr(HttpClient, "issue_seq")


def test_q375_identical_runtime_parsers_are_one() -> None:
    bodies: Counter[str] = Counter()
    for path in SRC.rglob("*.py"):
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            if isinstance(node, ast.FunctionDef) and node.name.endswith("parse_runtime"):
                bodies[ast.dump(ast.Module(body=node.body, type_ignores=[]))] += 1
    assert max(bodies.values()) == 1, bodies.most_common(1)[0][1]
