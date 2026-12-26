"""(fork) 自动清理关着时, 数据页的清理按钮和备份明细里的操作接口都删不了备份."""

from __future__ import annotations

import sqlite3
from contextlib import closing
from pathlib import Path

import pytest
from fastapi import FastAPI
from httpx import AsyncClient

from amane.db.backup_retention import get_cleanup_runner

SEEN = {"name": "backups/amane.db.pre-x-20260101T000000Z.bak", "size_bytes": 1, "created_at": "2026-01-01T00:00:00Z"}


def _backups(data: Path) -> list[Path]:
    made = []
    for day in range(1, 13):
        path = data / "backups" / f"amane.db.pre-x-202601{day:02d}T000000Z.bak"
        path.parent.mkdir(parents=True, exist_ok=True)
        with closing(sqlite3.connect(path)) as conn:
            conn.execute("CREATE TABLE metadata (number TEXT)")
            conn.execute("INSERT INTO metadata VALUES (?)", (f"N-{day}",))
            conn.commit()
        made.append(path)
    return made


@pytest.mark.asyncio(loop_scope="function")
async def test_neither_the_clear_button_nor_the_actions_can_delete_a_backup(app: FastAPI, client: AsyncClient) -> None:
    data = app.state.runtime.config.cold.data_dir
    made = _backups(data)

    items = {i["key"]: i for i in (await client.get("data-usage")).json()["items"]}
    assert items["data_dir/database_backup"]["clearable"] is False
    assert items["data_dir/database_backup"]["level"] == "protected"
    resp = await client.post("data-usage/clear", json={"keys": ["data_dir/database_backup"], "confirm_lossy": True})
    assert resp.status_code < 500
    if resp.status_code == 200:
        (result,) = resp.json()["results"]
        assert result["status"] == "failed" and "暂不自动清理" in result["error"]

    name = {"name": SEEN["name"], "size_bytes": SEEN["size_bytes"]}
    pin = {"name": SEEN["name"], "created_at": SEEN["created_at"], "tables": []}
    for url, body in (
        ("sealed/contents", {"items": [name]}),
        ("sealed/remove", {"items": [{**name, "basis": ""}]}),
        ("dismiss", {"name": None}),
        ("dismiss-missing", {"names": [name["name"]]}),
        ("confirm-preview", pin),
        ("confirm", pin),
    ):
        refused = await client.post(f"data-usage/backups/{url}", json=body)
        assert refused.status_code == 409, url
        assert "暂不自动清理" in refused.json()["detail"], url

    runner = get_cleanup_runner()
    assert runner is not None
    runner.request(manual=True)
    assert runner.wait(60)
    assert all(path.is_file() for path in made)
    listing = (await client.get("data-usage/backups")).json()
    assert listing["cleanup_enabled"] is False
    assert len(listing["entries"]) == 12
    assert not (listing["warnings"] or listing["sealed"] or listing["trash"] or listing["recent"])
    assert all(e["keep"] and e["pin"] is None and e["drop_reason"] is None for e in listing["entries"])
