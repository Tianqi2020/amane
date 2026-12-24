"""(fork) 设置改动留前后值, 能改回; 密钥只写「已改」."""

import pytest
from httpx import AsyncClient

from amane.db.repository import Repository

pytestmark = pytest.mark.asyncio(loop_scope="function")


async def test_change_is_recorded_and_can_be_reverted(client: AsyncClient, repo: Repository) -> None:
    old = (await client.get("config")).json()["scraping"]["placeholder_auto"]
    resp = await client.patch("config", json={"scraping": {"placeholder_auto": not old}})
    assert resp.status_code == 200, resp.text

    records, _ = await repo.list_undo_records(kind="config_change")
    assert "scraping.placeholder_auto" in records[0].title
    reverted = await client.post(f"config/history/{records[0].id}/revert")

    assert reverted.status_code == 200, reverted.text
    assert reverted.json()["scraping"]["placeholder_auto"] == old
    records, total = await repo.list_undo_records(kind="config_change")
    assert total == 2 and records[1].restored_at is not None
    assert (await client.post(f"config/history/{records[1].id}/revert")).status_code == 409


async def test_secret_is_not_written_and_survives_revert(client: AsyncClient, repo: Repository) -> None:
    await client.patch("config", json={"llm": {"api_key": "first-key-value"}})
    old = (await client.get("config")).json()["llm"]["model"]
    await client.patch("config", json={"llm": {"api_key": "second-key-value", "model": "another-model"}})

    records, _ = await repo.list_undo_records(kind="config_change")
    assert "llm.api_key 已改" in records[0].title and "key-value" not in records[0].title
    reverted = await client.post(f"config/history/{records[0].id}/revert")

    assert reverted.status_code == 200, reverted.text
    assert reverted.json()["llm"]["model"] == old
    assert reverted.json()["llm"]["api_key"] == "__REDACTED__"
