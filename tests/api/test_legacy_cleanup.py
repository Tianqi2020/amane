"""清除旧文件的接口: 设置关闭时预览与任务提交一律拒绝; 打开后预览可读, 批量提交不支持."""

from __future__ import annotations

from pathlib import Path
from typing import TYPE_CHECKING

import pytest
import pytest_asyncio
from httpx2 import ASGITransport, AsyncClient

from amane.api.routes import API_PREFIX
from amane.config import HotSettings, LegacyCleanupConfig
from amane.handlers import DISABLED_MESSAGE
from tests.api.conftest import make_app, ui_headers

if TYPE_CHECKING:
    from fastapi import FastAPI


@pytest_asyncio.fixture
async def enabled_client(tmp_path: Path):
    hot = HotSettings(legacy_cleanup=LegacyCleanupConfig(enabled=True))
    app: FastAPI = make_app(hot, tmp_path / "data", tmp_path / "logs", tmp_path / "files")
    ctx = app.router.lifespan_context(app)
    await ctx.__aenter__()
    async with AsyncClient(
        transport=ASGITransport(app=app), base_url=f"http://test{API_PREFIX}/", headers=await ui_headers(app)
    ) as c:
        yield c
    await ctx.__aexit__(None, None, None)


async def _library(client: AsyncClient, root: Path) -> int:
    root.mkdir(parents=True, exist_ok=True)
    created = await client.post("libraries", json={"path": str(root), "scan": False})
    assert created.status_code == 201
    return int(created.json()["id"])


def _submission(library_id: int) -> dict[str, object]:
    return {"type": "legacy_cleanup", "library_id": library_id, "preview_id": "nope", "include": []}


def test_defaults_are_all_off_except_empty_dir_removal() -> None:
    config = HotSettings().legacy_cleanup
    assert (config.enabled, config.after_organize, config.remove_empty_dirs) == (False, False, True)


@pytest.mark.asyncio(loop_scope="function")
async def test_disabled_rejects_preview_and_task(client: AsyncClient, safe_path: Path) -> None:
    library_id = await _library(client, safe_path / "lib")

    preview = await client.post(f"libraries/{library_id}/legacy-cleanup/preview")
    task = await client.post("tasks", json=_submission(library_id))

    assert preview.status_code == 409
    assert preview.json()["detail"] == DISABLED_MESSAGE
    assert task.status_code == 409
    assert task.json()["detail"] == DISABLED_MESSAGE
    listed = await client.get("tasks", params={"type": "legacy_cleanup"})
    assert listed.json()["total"] == 0


@pytest.mark.asyncio(loop_scope="function")
async def test_enabled_preview_of_empty_library_and_paging(enabled_client: AsyncClient, tmp_path: Path) -> None:
    library_id = await _library(enabled_client, tmp_path / "files" / "lib")

    created = await enabled_client.post(f"libraries/{library_id}/legacy-cleanup/preview")
    assert created.status_code == 200
    body = created.json()
    assert (body["films"], body["files"], body["total_size"], body["reported_films"]) == (0, 0, 0, 0)

    for section in ("cleanable", "reported"):
        page = await enabled_client.get(
            f"libraries/{library_id}/legacy-cleanup/preview/{body['preview_id']}/films", params={"section": section}
        )
        assert page.status_code == 200
        assert page.json()["items"] == [] and page.json()["total"] == 0


@pytest.mark.asyncio(loop_scope="function")
async def test_enabled_invalid_requests(enabled_client: AsyncClient, tmp_path: Path) -> None:
    library_id = await _library(enabled_client, tmp_path / "files" / "lib")

    missing_library = await enabled_client.post("libraries/9999/legacy-cleanup/preview")
    unknown_preview = await enabled_client.get(f"libraries/{library_id}/legacy-cleanup/preview/unknown/films")
    batch = await enabled_client.post("tasks/batch/submit", json={"submissions": [_submission(library_id)]})

    assert missing_library.status_code == 404
    assert unknown_preview.status_code == 404
    assert batch.status_code == 422
