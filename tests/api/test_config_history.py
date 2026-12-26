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
    assert (await client.get("config")).json()["scraping"]["placeholder_auto"] == old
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
    assert (await client.get("config")).json()["llm"]["model"] == old
    assert (await client.get("config")).json()["llm"]["api_key"] == "__REDACTED__"


async def test_revert_touches_only_what_that_change_touched(client: AsyncClient, repo: Repository) -> None:
    """改并发数 → 暂停整理 → 改回并发数: 暂停整理必须还在."""
    old = (await client.get("config")).json()["worker"]
    await client.patch("config", json={"worker": {**old, "concurrency": old["concurrency"] + 1}})
    records, _ = await repo.list_undo_records(kind="config_change")
    current = (await client.get("config")).json()["worker"]
    await client.patch("config", json={"worker": {**current, "held_types": ["organize"]}})

    reverted = await client.post(f"config/history/{records[0].id}/revert")

    assert reverted.status_code == 200, reverted.text
    worker = (await client.get("config")).json()["worker"]
    assert worker["concurrency"] == old["concurrency"] and worker["held_types"] == ["organize"]


async def test_revert_never_releases_the_organize_hold(client: AsyncClient, repo: Repository) -> None:
    worker = (await client.get("config")).json()["worker"]
    await client.patch("config", json={"worker": {**worker, "held_types": []}})
    await client.patch("config", json={"worker": {**worker, "held_types": ["organize"]}})
    records, _ = await repo.list_undo_records(kind="config_change")

    reverted = await client.post(f"config/history/{records[0].id}/revert")

    assert reverted.status_code == 200 and reverted.json()["skipped"], reverted.text
    assert (await client.get("config")).json()["worker"]["held_types"] == ["organize"]


async def test_revert_skips_items_changed_since(client: AsyncClient, repo: Repository) -> None:
    worker = (await client.get("config")).json()["worker"]
    await client.patch("config", json={"worker": {**worker, "concurrency": worker["concurrency"] + 1}})
    records, _ = await repo.list_undo_records(kind="config_change")
    await client.patch("config", json={"worker": {**worker, "concurrency": worker["concurrency"] + 2}})

    reverted = await client.post(f"config/history/{records[0].id}/revert")

    assert reverted.json()["reverted"] == 0 and "worker.concurrency" in reverted.json()["skipped"][0]
    assert (await client.get("config")).json()["worker"]["concurrency"] == worker["concurrency"] + 2


async def test_save_succeeds_when_the_record_cannot_be_written(
    client: AsyncClient, repo: Repository, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def full(**_kwargs: object) -> None:
        raise OSError("disk full")

    monkeypatch.setattr(repo, "record_kept", full)
    old = (await client.get("config")).json()["scraping"]["placeholder_auto"]

    resp = await client.patch("config", json={"scraping": {"placeholder_auto": not old}})

    assert resp.status_code == 200 and resp.json()["scraping"]["placeholder_auto"] is not old, resp.text
