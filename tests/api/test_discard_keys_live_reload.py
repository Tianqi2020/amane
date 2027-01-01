"""(fork, Q610) 弃置钥匙改了不用重启: 同一个 app 不重启, 删 / 导入弃置钥匙后马上经还原接口提交还原, 由后台 worker 执行."""

from __future__ import annotations

import asyncio
import base64
from typing import TYPE_CHECKING, Any

import pytest

from amane.db.models import TaskStatus, TaskType
from tests.handlers.test_discard import _make  # pyright: ignore[reportPrivateUsage]

if TYPE_CHECKING:
    from pathlib import Path

    from fastapi import FastAPI
    from httpx2 import AsyncClient

    from amane.db.repository import Repository

MASTER = "FAKE-master-key-0123456789abcdef"


async def _wait(repo: Repository, task_id: int) -> Any:
    for _ in range(600):
        task = await repo.get_task(task_id)
        assert task is not None
        if task.status in (TaskStatus.DONE, TaskStatus.FAILED):
            return task
        await asyncio.sleep(0.05)
    raise AssertionError(f"task {task_id} not finished")


@pytest.mark.asyncio(loop_scope="function")
@pytest.mark.parametrize("rebuild_on_delete", [True, False], ids=["as-shipped", "control-no-rebuild"])
async def test_restore_right_after_delete_and_import(
    app: FastAPI,
    client: AsyncClient,
    repo: Repository,
    tmp_path: Path,
    fake_rar: str,
    monkeypatch: pytest.MonkeyPatch,
    rebuild_on_delete: bool,
) -> None:
    case = await _make(repo, tmp_path, fake_rar)
    settings = {"rar_path": fake_rar, "archive_root": str(case.root), "recovery_percent": 0, "password": "FAKE-OLD"}
    assert (await client.patch("config", json={"discard": settings})).status_code == 200
    metadata_id = case.metadata.id
    assert metadata_id is not None
    runtime = app.state.runtime

    task = await repo.create_task(task_type=TaskType.DISCARD, payload=case.payload())
    assert task.id is not None
    done = await _wait(repo, task.id)
    assert done.status is TaskStatus.DONE, done.error
    assert not case.videos[0].exists()

    async def restore() -> Any:
        response = await client.post(f"metadata/{metadata_id}/discard/restore", json={})
        assert response.status_code == 202, response.text
        return await _wait(repo, response.json()["task_id"])

    [old] = (await client.get("discard/keys")).json()["items"]
    assert (await client.patch("config", json={"discard": {"password": "FAKE-NEW"}})).status_code == 200
    # 删之前先经导出接口拿一份真的导出文件 (fake rar), 后面原样导回
    exported = await client.post("discard/keys/export", json={"master_key": MASTER})
    assert exported.status_code == 200, exported.status_code
    retired = await client.post(f"discard/keys/{old['id']}/retire", json={"all": True, "confirm": old["packs"]})
    assert retired.status_code == 200, retired.text

    if not rebuild_on_delete:

        async def no_rebuild(**_: object) -> bool:
            return False

        monkeypatch.setattr(runtime, "apply_rebuild", no_rebuild)

    assert (await client.delete(f"discard/keys/{old['id']}")).status_code == 204
    assert old["id"] not in {i["id"] for i in (await client.get("discard/keys")).json()["items"]}

    after_delete = await restore()

    if not rebuild_on_delete:  # 对照: 去掉删除后的重建, 处理器仍拿着旧钥匙表, 还原照样成功
        assert after_delete.status is TaskStatus.DONE, after_delete.error
        assert case.videos[0].exists()
        return
    assert after_delete.status is TaskStatus.FAILED
    assert "密码已不在设置里" in (after_delete.error or ""), after_delete.error
    assert not case.videos[0].exists()

    imported = await client.post(
        "discard/keys/import",
        json={"master_key": MASTER, "file_base64": base64.b64encode(exported.content).decode()},
    )
    assert imported.status_code == 200 and imported.json()["keys_added"] == 1, imported.text

    after_import = await restore()

    assert after_import.status is TaskStatus.DONE, after_import.error
    assert case.videos[0].exists()
    assert app.state.runtime is runtime  # 全程同一个 app, 没有重启
