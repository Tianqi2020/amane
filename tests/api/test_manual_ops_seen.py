"""(fork) 写盘恢复告警的「知道了」「再试一次」只处理告警上列出的记录."""

from collections.abc import Iterator
from pathlib import Path

import pytest
from httpx2 import AsyncClient

from amane.library import op_intents


@pytest.fixture
def intents(client: AsyncClient, tmp_path: Path) -> Iterator[None]:
    op_intents.configure(tmp_path / "intents")
    yield
    op_intents.configure(None)


def _kept() -> str:
    token = op_intents.begin("delete")
    assert token is not None
    op_intents.mark_kept(token, "拿不准")
    return token


def _offline() -> str:
    token = op_intents.begin("delete")
    assert token is not None
    op_intents.mark_kept(token, "盘读不到", offline=True)
    return token


@pytest.mark.asyncio(loop_scope="function")
async def test_dismiss_leaves_records_that_were_not_listed(client: AsyncClient, intents: None) -> None:
    listed = _kept()
    later = _kept()
    url = "system/alerts/manual-ops/dismiss"
    assert (await client.post(url)).status_code == 422
    assert (await client.post(url, json={"tokens": [listed]})).status_code == 409
    assert len(op_intents.pending()) == 2
    assert (await client.post(url, json={"tokens": [listed, later]})).status_code == 204
    assert op_intents.pending() == []


@pytest.mark.asyncio(loop_scope="function")
async def test_retry_leaves_records_that_were_not_listed(client: AsyncClient, intents: None) -> None:
    listed = _offline()
    url = "system/alerts/manual-ops/retry"
    assert (await client.post(url)).status_code == 422
    later = _offline()
    assert (await client.post(url, json={"tokens": [listed]})).status_code == 409
    assert {r["token"] for r in op_intents.pending()} == {listed, later}
