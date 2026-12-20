"""/localized-names: 未启用时为空、手动中文版写入与撤销 (撤销后排一条只处理这个名字的生成)、生成任务不重复排、覆盖率."""

from __future__ import annotations

from typing import TYPE_CHECKING

import pytest

from amane.db.models import TaskType

if TYPE_CHECKING:
    from fastapi import FastAPI
    from httpx2 import AsyncClient

    from amane.db.repository import Repository


@pytest.mark.asyncio
async def test_localized_names_api(client: AsyncClient, repo: Repository, app: FastAPI) -> None:
    await repo.upsert_metadata("ABC-001", title="妻が寝取られた", actors=["三上悠亜", "あおいれな"], series="ナンパ")
    assert (await client.get("localized-names/map")).json()["items"] == {}
    assert (await client.post("localized-names/generate", json={})).status_code == 409

    assert (await client.patch("config", json={"name_zh": {"enabled": True}})).status_code == 200
    body = (await client.put("localized-names", json={"kind": "actor", "name": "あおいれな", "value": "葵玲奈"})).json()
    assert body["items"]["actor"]["あおいれな"] == {"value": "葵玲奈", "origin": "manual", "status": "ok"}
    assert (await client.get("localized-names/map")).json()["items"]["actor"]["あおいれな"]["value"] == "葵玲奈"
    looked = (await client.post("localized-names/lookup", json={"kind": "actor", "names": ["あおいれな", "无"]})).json()
    assert list(looked["items"]["actor"]) == ["あおいれな"]

    body = (await client.put("localized-names", json={"kind": "actor", "name": "あおいれな", "value": None})).json()
    assert body["items"]["actor"] == {}
    queued = await repo.find_tasks(task_types=[TaskType.NAME_LOCALIZE])
    assert [t.payload["names"] for t in queued] == [["あおいれな"]]

    assert (await client.put("localized-names", json={"kind": "actor", "name": " ", "value": "x"})).status_code == 422
    assert (await client.put("localized-names", json={"kind": "nope", "name": "a"})).status_code == 422
    assert (await client.post("localized-names/generate", json={"machine": False})).status_code == 409  # 上面已排了一条

    stats = (await client.get("localized-names/stats")).json()
    assert stats["enabled"] is True and stats["kinds"]["actor"]["names"] == 2
    assert stats["kinds"]["actor"]["counts"]["missing"] == 2
    assert "title" not in stats["kinds"]
