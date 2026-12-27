"""(fork) 「标记 / 人工判定」类写接口只认本人; 每个写接口与工具都要归类."""

from urllib.parse import quote

import pytest
from fastapi import FastAPI
from fastapi.routing import iter_route_contexts
from httpx2 import AsyncClient

from amane.agent.external import build_registry
from amane.api.human_only import E2E_ENV, HUMAN_ONLY, HUMAN_ONLY_TOOLS, REFUSAL, SCRIPT_ALLOWED, SCRIPT_TOOLS
from amane.db.models import TaskType
from amane.db.repository import Repository

_WRITES = {"POST", "PUT", "PATCH", "DELETE"}
_APPROVAL = "好的, 加上这条标记"
_APPROVED = {"X-Amane-Operator": "sync-script", "X-Amane-Approval": quote(_APPROVAL)}
_HOLD = {"numbers": ["AAA-001"], "reason": "other"}
_ORGANIZE = {"type": "organize", "library_id": 1}
_AUTOMATION = {"Origin": "http://test", "User-Agent": "Playwright/1.50"}


def test_every_write_route_is_classified(app: FastAPI) -> None:
    routes = {
        (method, context.path)
        for context in iter_route_contexts(app.routes)
        if context.path and context.path.startswith("/api/")
        for method in (context.methods or set()) & _WRITES
    }
    allowed = [key for reason, keys in SCRIPT_ALLOWED if reason for key in keys]
    assert len(allowed) == len(set(allowed))
    assert not HUMAN_ONLY & set(allowed)
    # 新接口须归入 ``HUMAN_ONLY`` 或 ``SCRIPT_ALLOWED``; 表里不能留已经不存在的路由
    assert sorted(routes - HUMAN_ONLY - set(allowed)) == []
    assert sorted((HUMAN_ONLY | set(allowed)) - routes) == []


def test_every_tool_is_classified() -> None:
    names = set(build_registry())
    assert not HUMAN_ONLY_TOOLS & SCRIPT_TOOLS
    assert names == HUMAN_ONLY_TOOLS | SCRIPT_TOOLS


@pytest.fixture
async def script(client: AsyncClient) -> AsyncClient:
    """不带任何浏览器请求头的客户端."""
    del client.headers["Origin"]
    return client


@pytest.mark.asyncio(loop_scope="function")
@pytest.mark.parametrize(
    "headers",
    [
        {},
        {"X-Amane-Operator": "sync-script"},
        {"X-Amane-Approval": quote(_APPROVAL)},  # 没报名字
        {"X-Amane-Operator": "sync-script", "X-Amane-Approval": "ok"},  # 不足 4 字
        {"X-Amane-Operator": "sync-script", "X-Amane-Approval": "%0A%0A%0A%0A%0A"},  # 只有控制字符
        {"X-Amane-Operator": "sync-script", "X-Amane-Approval": "x" * 501},
        _AUTOMATION,
    ],
)
async def test_marking_is_refused_without_the_user(
    script: AsyncClient, repo: Repository, monkeypatch: pytest.MonkeyPatch, headers: dict[str, str]
) -> None:
    monkeypatch.delenv(E2E_ENV, raising=False)
    resp = await script.post("holds", json=_HOLD, headers=headers)
    assert resp.status_code == 403 and resp.json()["detail"] == REFUSAL
    assert await repo.list_processing_holds() == []


@pytest.mark.asyncio(loop_scope="function")
async def test_marking_with_the_users_words_is_recorded(script: AsyncClient, repo: Repository) -> None:
    assert (await script.post("holds", json=_HOLD, headers=_APPROVED)).status_code == 200
    [item] = (await script.get("operation-log")).json()["items"]
    assert (item["operator"], item["approval"]) == ("api:sync-script", _APPROVAL)


@pytest.mark.asyncio(loop_scope="function")
async def test_e2e_mode_only_admits_automated_browsers(script: AsyncClient, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(E2E_ENV, "1")
    assert (await script.post("holds", json=_HOLD)).status_code == 403
    assert (await script.post("holds", json=_HOLD, headers=_AUTOMATION)).status_code == 200


@pytest.mark.asyncio(loop_scope="function")
@pytest.mark.parametrize(
    ("method", "path", "body"),
    [
        ("PATCH", "config", {"watermark": {"enabled": True}}),
        ("POST", "tasks/worker/hold", {"types": ["scrape"]}),
        ("POST", "tasks/worker/release", {"types": ["scrape"]}),
        ("POST", "tasks", _ORGANIZE),
        ("POST", "tasks/batch/submit", {"submissions": [{"type": "cleanup"}, _ORGANIZE]}),
        ("POST", "tools/submit_task", {"args": {"submission": _ORGANIZE}}),
        ("POST", "provenance/redo", {"stage": "nfo_write", "metadata_ids": [1]}),
        ("POST", "reviews/unresolved/requeue-organize?dry_run=false&confirm=true", {}),
        ("POST", "tools/delete_metadata", {"args": {"metadata_id": 1, "confirm": True}}),
    ],
)
async def test_settings_task_types_organize_and_tools_are_refused(
    script: AsyncClient, repo: Repository, method: str, path: str, body: dict[str, object]
) -> None:
    before = len(await repo.list_tasks())
    resp = await script.request(method, path, json=body)
    assert resp.status_code == 403 and resp.json()["detail"] == REFUSAL
    assert len(await repo.list_tasks()) == before


@pytest.mark.asyncio(loop_scope="function")
async def test_requeueing_a_failed_organize_task_is_refused(
    script: AsyncClient, repo: Repository, stop_worker: None
) -> None:
    organize = await repo.create_task(TaskType.ORGANIZE, {"library_id": 1})
    assert organize.id is not None
    await repo.fail_queued_tasks(error="boom", task_ids=[organize.id])
    for path, body in (
        ("tasks/batch", {"action": "retry", "task_ids": [organize.id]}),
        ("tasks/batch", {"action": "retry", "status": ["failed"]}),
        ("tools/retry_task", {"args": {"task_id": organize.id}}),
    ):
        resp = await script.post(path, json=body)
        assert resp.status_code == 403, (path, resp.text)
    assert len(await repo.list_tasks()) == 1


@pytest.mark.asyncio(loop_scope="function")
async def test_other_writes_stay_open_to_scripts(script: AsyncClient, repo: Repository) -> None:
    preview = await script.post("reviews/unresolved/requeue-organize")  # 预演: 只数不排
    assert preview.status_code == 200 and preview.json()["dry_run"] is True
    assert (await script.post("tasks", json={"type": "cleanup"})).status_code == 202
    assert (await script.post("tools/sql_explore", json={"args": {"sql": "SELECT 1"}})).status_code == 200
