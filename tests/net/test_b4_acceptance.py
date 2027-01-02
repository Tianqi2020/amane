"""(fork) 网络层与来源库的验收用例 (台账 Q349 / Q412 / Q450)."""

from __future__ import annotations

import ast
import asyncio
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock

import pytest

import amane
from amane.crawlers.http import HttpClient
from amane.net.http import RateLimiters, WebClient

_SRC = Path(amane.__file__).parent
_PACKAGES = ("net", "sources", "connections")


def _modules() -> list[tuple[str, ast.Module]]:
    return [
        (f"{package}/{path.name}", ast.parse(path.read_bytes()))
        for package in _PACKAGES
        for path in sorted((_SRC / package).glob("*.py"))
    ]


def test_q349_get_json_never_calls_the_response_json_method(monkeypatch: pytest.MonkeyPatch) -> None:
    """curl_cffi 的 ``Response.json()`` 可能走 orjson."""

    class _Reply:
        content = b'{"a": 1}'
        text = '{"a": 1}'
        charset_encoding = None
        status_code = 200

        def json(self) -> Any:
            raise AssertionError("orjson path")

    async def run() -> Any:
        client = WebClient(limiters=RateLimiters(default_rate=1000))
        monkeypatch.setattr(client, "request", AsyncMock(return_value=_Reply()))
        try:
            return await client.get_json("https://a.test/x")
        finally:
            await client.close()

    assert asyncio.run(run()) == {"a": 1}


def test_q412_no_fixed_tmp_names() -> None:
    """固定的 ``<文件>.tmp``: 两处同时写会互相踩."""
    found = [
        f"{name}:{node.lineno}"
        for name, tree in _modules()
        for node in ast.walk(tree)
        if isinstance(node, ast.Call)
        and isinstance(node.func, ast.Attribute)
        and node.func.attr in ("with_suffix", "with_name")
        and any(isinstance(c, ast.Constant) and str(c.value).endswith(".tmp") for a in node.args for c in ast.walk(a))
    ]
    assert found == []


@pytest.mark.asyncio
async def test_q450_rendered_missing_page_is_not_unreachable() -> None:
    """渲染出来的站点 404 页: 连得上, 不算不可访问."""
    client = HttpClient.__new__(HttpClient)
    client._render = AsyncMock(return_value="<html><title>404 Not Found</title></html>")  # type: ignore[method-assign]

    outcome = await client._check_rendered("https://a.test/x", headers=None, cookies=None)

    assert str(outcome.status) != "failed"
