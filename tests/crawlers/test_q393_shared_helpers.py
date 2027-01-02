"""(fork) Q393 (G03b-13): 原来函数体相同的小函数只留一份, 行为不变."""

from __future__ import annotations

import ast
from collections import Counter
from pathlib import Path
from unittest.mock import AsyncMock

import pytest

from amane.crawlers.host_gate import paced_page
from amane.crawlers.http import HttpClient
from amane.crawlers.parsing import dashed_number
from amane.net.errors import FailureKind, FailureReason, RequestError, RequestFailure

CRAWLERS = Path(__file__).parents[2] / "src" / "amane" / "crawlers"


def test_q393_identical_helpers_exist_once() -> None:
    seen: Counter[str] = Counter()
    for path in CRAWLERS.rglob("*.py"):
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            if not isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef):
                continue
            if node.name in ("page_number", "_detail_pages", "_cache_put", "_fetch_detail", "_get"):
                body = node.body[1:] if ast.get_docstring(node) else node.body
                seen[node.name + ast.dump(ast.Module(body=body, type_ignores=[]))] += 1
    assert [key.split("Module")[0] for key, count in seen.items() if count > 1] == []


@pytest.mark.parametrize(
    ("number", "expected"), [("sdnm534", "SDNM-534"), ("START_58", "START-058"), (" abc 7 ", "ABC-007"), ("???", None)]
)
def test_q393_dashed_number(number: str, expected: str | None) -> None:
    assert dashed_number(number) == expected


@pytest.mark.asyncio
async def test_q393_paced_page_treats_404_as_absent_and_raises_the_rest() -> None:
    web = AsyncMock()
    web.offline_replay = True
    client = HttpClient(web=web)

    def failure(reason: FailureReason, status: int) -> RequestError:
        return RequestError(
            "u", RequestFailure(kind=FailureKind.HTTP_STATUS, status=status, message="x", reason=reason)
        )

    web.get_text.side_effect = failure(FailureReason.NOT_FOUND, 404)
    assert await paced_page(client, "https://example.test/a", None, host="example.test", interval=0) is None
    web.get_text.side_effect = failure(FailureReason.RATE_LIMITED, 429)
    with pytest.raises(RequestError):
        await paced_page(client, "https://example.test/a", None, host="example.test", interval=0)
