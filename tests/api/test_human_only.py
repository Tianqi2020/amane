"""(fork) 「标记 / 人工判定」类写接口只认本人; 每个写接口与工具都要归类."""

from urllib.parse import quote

import pytest
import pytest_asyncio
from fastapi import FastAPI
from fastapi.routing import iter_route_contexts
from httpx2 import AsyncClient

from amane.agent.external import build_registry
from amane.api.human_only import (
    E2E_ENV,
    GUARDED_TASK_TYPES,
    HUMAN_ONLY,
    HUMAN_ONLY_TOOLS,
    REFUSAL,
    SCRIPT_ALLOWED,
    SCRIPT_TOOLS,
)
from amane.db.cloud115_models import Cloud115Job, Cloud115JobKind, Cloud115JobStatus
from amane.db.models import RESULT_REDO_KEY, TASK_CANCEL_ERROR, TaskStatus, TaskType, system_cancel_error
from amane.db.repository import Repository
from amane.handlers.cloud115_stale import STALE_APPLY_MESSAGE
from tests.api.conftest import as_script

_WRITES = {"POST", "PUT", "PATCH", "DELETE"}
_APPROVAL = "好的, 加上这条标记"
_APPROVED = {"X-Amane-Operator": "sync-script", "X-Amane-Approval": quote(_APPROVAL)}
_MAPPING = {"source_name": "写法甲", "action": "keep"}
_ORGANIZE = {"type": "organize", "library_id": 1}
_AUTOMATION = {"Origin": "http://test", "User-Agent": "Playwright/1.50"}
_DELETE = {"type": "delete", "library_id": 1, "inventory_id": "x"}
_LEGACY = {"type": "legacy_cleanup", "library_id": 1, "preview_id": "x", "include": [1]}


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


@pytest_asyncio.fixture
async def script(client: AsyncClient) -> AsyncClient:
    """不带任何浏览器请求头的客户端."""
    as_script(client)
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
    resp = await script.put("genres/mappings", json=_MAPPING, headers=headers)
    assert resp.status_code == 403 and resp.json()["detail"] == REFUSAL
    assert "写法甲" not in {row.source_name for row in await repo.list_genre_mappings()}


@pytest.mark.asyncio(loop_scope="function")
async def test_marking_with_the_users_words_is_recorded(script: AsyncClient, repo: Repository) -> None:
    assert (await script.put("genres/mappings", json=_MAPPING, headers=_APPROVED)).status_code == 204
    [item] = (await script.get("operation-log")).json()["items"]
    assert (item["operator"], item["approval"]) == ("api:sync-script", _APPROVAL)


@pytest.mark.asyncio(loop_scope="function")
async def test_e2e_mode_only_admits_automated_browsers(script: AsyncClient, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(E2E_ENV, "1")
    assert (await script.put("genres/mappings", json=_MAPPING)).status_code == 403
    assert (await script.put("genres/mappings", json=_MAPPING, headers=_AUTOMATION)).status_code == 204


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
        ("POST", "tasks", _DELETE),
        ("POST", "tasks", _LEGACY),
        ("POST", "tasks/batch/submit", {"submissions": [_DELETE]}),
        ("POST", "tools/submit_task", {"args": {"submission": _DELETE, "confirm": True}}),
        ("POST", "libraries", {"path": "x"}),
        ("POST", "tools/create_library", {"args": {"path": "x"}}),
        ("DELETE", "libraries/1", {}),
        ("POST", "tools/delete_library", {"args": {"library_id": 1, "confirm": True}}),
        ("POST", "media/batch/delete", {"ids": [1]}),
        ("DELETE", "media/1", {}),
        ("POST", "test-mode/commit", {}),
        ("POST", "transcode/replace", {"ids": [1]}),
        ("POST", "transcode/restore", {"ids": [1]}),
        ("POST", "cloud115/apply", {}),
        ("POST", "cloud115/batches/x/undo", {}),
        ("POST", "cloud115/repack/originals/1/undo", {}),
        ("POST", "libraries/1/image-trash/purge", {"batches": ["b1"]}),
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
    assert (await script.post("tasks", json={"type": "r18_import"})).status_code == 202
    assert (await script.post("tools/sql_explore", json={"args": {"sql": "SELECT 1"}})).status_code == 200


@pytest.mark.asyncio(loop_scope="function")
@pytest.mark.parametrize("task_type", sorted(GUARDED_TASK_TYPES))
@pytest.mark.parametrize("as_sent", [int, str, float])  # ``"12"`` / ``12.0`` 过得了工具 schema, 一样要挡
async def test_retrying_guarded_tasks_through_the_tool(
    script: AsyncClient, repo: Repository, stop_worker: None, task_type: TaskType, as_sent: type
) -> None:
    # seen: 115 整理没记清单的不许重试 (R-94)
    task = await repo.create_task(task_type, {"library_id": 1, "seen": []})
    assert task.id is not None
    await repo.fail_queued_tasks(error="boom", task_ids=[task.id])
    resp = await script.post("tools/retry_task", json={"args": {"task_id": as_sent(task.id), "confirm": True}})
    assert resp.status_code == 403, resp.text
    resp = await script.post("tasks/batch", json={"action": "retry", "type": [task_type], "status": ["failed"]})
    assert resp.status_code == 403, resp.text
    assert len(await repo.list_tasks()) == 1
    body = {"args": {"task_id": as_sent(task.id), "confirm": True}}
    resp = await script.post("tools/retry_task", json=body, headers=_APPROVED)
    assert resp.status_code == 200, resp.text
    assert len(await repo.list_tasks()) == 2


@pytest.mark.asyncio(loop_scope="function")
async def test_retrying_an_old_apply_through_the_tool_is_refused(
    script: AsyncClient, repo: Repository, stop_worker: None
) -> None:
    """带用户原话也重试不了没记清单的 115 整理任务 (R-94)."""
    task = await repo.create_task(TaskType.CLOUD115_APPLY, {"library_id": 1})
    assert task.id is not None
    await repo.fail_queued_tasks(error="boom", task_ids=[task.id])
    body = {"args": {"task_id": task.id, "confirm": True}}
    resp = await script.post("tools/retry_task", json=body, headers=_APPROVED)
    assert resp.status_code == 200, resp.text
    assert resp.json() == {"error": STALE_APPLY_MESSAGE}
    assert len(await repo.list_tasks()) == 1


@pytest.mark.asyncio(loop_scope="function")
@pytest.mark.parametrize("task_type", [TaskType.ORGANIZE, TaskType.NFO_FIELD_SYNC])
async def test_redoing_guarded_tasks_needs_the_user(
    script: AsyncClient, repo: Repository, stop_worker: None, task_type: TaskType
) -> None:
    task = await repo.create_task(task_type, {"library_id": 1})
    assert task.id is not None
    assert await repo.claim_next_task() is not None
    await repo.complete_task_with_followups(task.id, {RESULT_REDO_KEY: {"library_id": 1}}, [])
    resp = await script.post(f"tasks/{task.id}/redo-failed")
    assert resp.status_code == 403 and resp.json()["detail"] == REFUSAL
    assert len(await repo.list_tasks()) == 1
    resp = await script.post(f"tasks/{task.id}/redo-failed", headers=_APPROVED)
    assert resp.status_code == 202, resp.text


@pytest.mark.asyncio(loop_scope="function")
@pytest.mark.parametrize(
    "patch",
    [
        {"auto_organize": True},
        {"move_mode": "copy"},
        {"path": "x"},
        {"video_template": "{number}"},
        {"organize_target_id": 1},
        {"organize_target_path": "x"},
        {"misfit_target_path": "x"},
    ],
)
async def test_organize_settings_of_a_library_need_the_user(
    script: AsyncClient, repo: Repository, patch: dict[str, object]
) -> None:
    library = await repo.create_library(name="库", path="/lib")
    for method, path, body in (
        ("PATCH", f"libraries/{library.id}", patch),
        ("POST", "tools/update_library", {"args": {"library_id": str(library.id), "patch": patch}}),
    ):
        resp = await script.request(method, path, json=body)
        assert resp.status_code == 403 and resp.json()["detail"] == REFUSAL, (path, resp.text)
    [after] = await repo.list_libraries()
    assert after.model_dump() == library.model_dump()


@pytest.mark.asyncio(loop_scope="function")
async def test_other_library_settings_stay_open_to_scripts(script: AsyncClient, repo: Repository) -> None:
    library = await repo.create_library(name="库", path="/lib")
    assert (await script.patch(f"libraries/{library.id}", json={"name": "改名"})).status_code == 200
    body = {"args": {"library_id": library.id, "patch": {"name": "再改名"}}}
    assert (await script.post("tools/update_library", json=body)).status_code == 200
    [after] = await repo.list_libraries()
    assert after.name == "再改名"


_DATA_DESTROYING = [
    ("POST", "data-usage/clear", {"keys": ["data_dir/image_cache"], "confirm_lossy": True}),
    ("POST", "data-usage/clear", {"keys": ["data_dir/undo_records"], "confirm_lossy": True}),
    ("POST", "cloud115/jobs/undiscard", {"metadata_ids": [1]}),
    ("POST", "discard/keys/no-such-key/retire", {"all": True, "confirm": 1}),
    ("DELETE", "discard/keys/no-such-key", None),
    ("POST", "data-usage/backups/confirm", {}),
    ("POST", "data-usage/backups/sealed/remove", {}),
    ("POST", "media/batch/restore-nfo", {}),
    ("POST", "media/batch/update-file-marks", {}),
    ("POST", "media/batch/update-nfo-rating", {}),
    ("POST", "metadata/discard/movie-nfo/backfill", {}),
    ("POST", "metadata/discard/data-pack/backfill", {}),
    ("POST", "downloads", {"numbers": ["ABC-001"]}),
    ("POST", "cloud115/jobs/1/replace-old-task", {"old_tasks_token": "x"}),
    ("POST", "downloads/cancel", {"numbers": ["ABC-001"]}),
    ("POST", "downloads/research", {"numbers": ["ABC-001"]}),
    ("DELETE", "downloads/ABC-001", None),
    ("POST", "cloud115/repack/start", {}),
    ("POST", "transcode/upload", {}),
    ("POST", "plugins", {}),
    ("POST", "dependencies/x/install", None),
    ("POST", "test-mode/undo", {}),
    ("POST", "test-mode/clear-residues", {}),
]


@pytest.mark.asyncio(loop_scope="function")
@pytest.mark.parametrize(("method", "path", "body"), _DATA_DESTROYING)
async def test_data_destroying_writes_need_the_user(
    client: AsyncClient, method: str, path: str, body: dict[str, object] | None
) -> None:
    """脚本不带同意原话 403; 带上原话、或界面里点的, 过得了这道闸 (后面按各自的规则答复).

    (Q429) 名单含批量改写 NFO 与海报、补写 movie.nfo、测试模式撤回与清残留."""
    from_ui = await client.request(method, path, json=body)
    assert from_ui.json() != {"detail": REFUSAL}
    as_script(client)
    refused = await client.request(method, path, json=body, headers={"X-Amane-Operator": "sync-script"})
    assert refused.status_code == 403 and refused.json()["detail"] == REFUSAL
    approved = await client.request(method, path, json=body, headers=_APPROVED)
    assert approved.status_code != 403


_SYNCING = [
    ("POST", "tasks", {"type": "nfo_tag_repair", "confirm_all": True}),
    ("POST", "tasks", {"type": "tag_translation_repair", "confirm_all": True}),
    ("POST", "tasks", {"type": "tag_translate_leftover", "confirm_all": True}),
    ("POST", "tasks/batch/submit", {"submissions": [{"type": "nfo_tag_repair", "confirm_all": True}]}),
    ("POST", "tools/submit_task", {"args": {"submission": {"type": "actor_scrape", "actor_id": 1}, "confirm": True}}),
    ("POST", "localized-names/refresh-wiki", None),
    ("POST", "actors/recompute", {}),
]


@pytest.mark.asyncio(loop_scope="function")
@pytest.mark.parametrize(("method", "path", "body"), _SYNCING)
async def test_syncing_nfo_from_a_script_needs_the_user(
    script: AsyncClient, app: FastAPI, repo: Repository, stop_worker: None, method: str, path: str, body: object
) -> None:
    app.state.runtime.config.hot.facet_dedup.sync_nfo = True
    refused = await script.request(method, path, json=body)
    assert refused.status_code == 403 and refused.json()["detail"] == REFUSAL, refused.text
    assert await repo.list_tasks() == []
    approved = await script.request(method, path, json=body, headers=_APPROVED)
    assert approved.status_code != 403, approved.text
    app.state.runtime.config.hot.facet_dedup.sync_nfo = False  # 设置关着不写 NFO, 不必带原话
    assert (await script.request(method, path, json=body)).status_code != 403


@pytest.mark.asyncio(loop_scope="function")
async def test_retrying_a_task_that_syncs_nfo_needs_the_user(
    script: AsyncClient, app: FastAPI, repo: Repository, stop_worker: None
) -> None:
    app.state.runtime.config.hot.facet_dedup.sync_nfo = True
    task = await repo.create_task(TaskType.NFO_TAG_REPAIR, {})
    assert task.id is not None
    await repo.fail_queued_tasks(error="boom", task_ids=[task.id])
    body = {"action": "retry", "task_ids": [task.id]}
    assert (await script.post("tasks/batch", json=body)).status_code == 403
    args = {"args": {"task_id": task.id, "confirm": True}}
    assert (await script.post("tools/retry_task", json=args)).status_code == 403
    assert len(await repo.list_tasks()) == 1
    assert (await script.post("tasks/batch", json=body, headers=_APPROVED)).status_code == 200


def test_guarded_task_types_are_pinned() -> None:
    """名单写死: 从里面去掉任何一类都要在这里改, 并说明为什么脚本可以不经用户同意排它."""
    assert {t.value for t in GUARDED_TASK_TYPES} == {
        "organize",
        "delete",
        "legacy_cleanup",
        "discard",
        "discard_restore",
        "discard_movie_nfo",
        "discard_data_pack",
        "test_mode_undo",
        "nfo_field_sync",
        "file_marks",
        "transcode_replace",
        "cloud115_apply",
        "genre_canonicalize",
        "facet_names_sync",
        "facet_dedup",
        "actor_dup_merge",
        "poster_upscale",
        "upscale",
        "actor_push",
        "cleanup",
    }


@pytest.mark.asyncio(loop_scope="function")
async def test_schedules_of_guarded_types_need_the_user(script: AsyncClient, repo: Repository) -> None:
    body = {"cron": "0 3 * * *", "submission": {"type": "cleanup"}}
    assert (await script.post("schedules", json=body)).status_code == 403
    assert (await script.post("tools/create_schedule", json={"args": body | {"confirm": True}})).status_code == 403
    assert (await repo.list_schedules()) == []
    created = await script.post("schedules", json=body, headers=_APPROVED)
    assert created.status_code == 201, created.text
    path = f"schedules/{created.json()['id']}"
    assert (await script.post(f"{path}/trigger")).status_code == 403
    assert (await script.patch(path, json={"enabled": True})).status_code == 403
    assert (await script.post(f"{path}/trigger", headers=_APPROVED)).status_code == 200


@pytest.mark.asyncio(loop_scope="function")
@pytest.mark.parametrize(
    ("path", "body"),
    [
        ("discard/keys/export", {"master_key": "x" * 32}),
        ("discard/keys/export/saved", {"key_ids": []}),
    ],
)
async def test_marking_keys_as_exported_needs_the_user(script: AsyncClient, path: str, body: object) -> None:
    refused = await script.post(path, json=body)
    assert refused.status_code == 403 and refused.json()["detail"] == REFUSAL


@pytest.mark.asyncio(loop_scope="function")
async def test_external_retry_with_the_users_words_still_needs_confirm(
    script: AsyncClient, repo: Repository, stop_worker: None
) -> None:
    task = await repo.create_task(TaskType.TRANSCODE_REPLACE, {})
    assert task.id is not None
    await repo.fail_queued_tasks(error="boom", task_ids=[task.id])
    response = await script.post("tools/retry_task", json={"args": {"task_id": task.id}}, headers=_APPROVED)
    assert response.status_code == 409, response.text
    assert len(await repo.list_tasks()) == 1


@pytest.mark.asyncio(loop_scope="function")
async def test_retrying_an_undiscard_job_needs_the_user(script: AsyncClient, repo: Repository) -> None:
    job = await repo.cloud115_add_job(
        Cloud115Job(kind=Cloud115JobKind.UNDISCARD, number="ABC-001", match_key="abc-001")
    )
    assert job.id is not None
    await repo.cloud115_change_job(job.id, status=Cloud115JobStatus.CANCELED)
    body = {"ids": [job.id]}
    refused = await script.post("cloud115/jobs/retry", json=body)
    assert refused.status_code == 403 and refused.json()["detail"] == REFUSAL
    after = await repo.cloud115_job(job.id)
    assert after is not None and after.status == Cloud115JobStatus.CANCELED
    assert (await script.post("cloud115/jobs/retry", json=body, headers=_APPROVED)).status_code != 403


@pytest.mark.asyncio(loop_scope="function")
@pytest.mark.parametrize("task_type", sorted(GUARDED_TASK_TYPES))
# 后一种是恢复时选「重新开始」后旧任务记的系统取消
@pytest.mark.parametrize("error", [TASK_CANCEL_ERROR, system_cancel_error("恢复时重新提交")])
async def test_retrying_a_cancelled_guarded_task_by_id_needs_the_user(
    script: AsyncClient, repo: Repository, stop_worker: None, task_type: TaskType, error: str
) -> None:
    """(Q614) 已取消的任务以 ``failed`` 落库、按状态筛选时不算; 按号重试照样能重排, 放行检查得查同一批."""
    task = await repo.create_task(task_type, {"library_id": 1, "seen": []})
    scrape = await repo.create_task(TaskType.SCRAPE, {"number": "ABC-1"})
    assert task.id is not None and scrape.id is not None
    await repo.fail_queued_tasks(error=error, task_ids=[task.id])
    await repo.fail_queued_tasks(error="boom", task_ids=[scrape.id])
    # 沙盒复现的原样请求: 只报名字, 不带原话; 混在别的失败任务里一样
    named = {"X-Amane-Operator": "sync-script"}
    for ids in ([task.id], [scrape.id, task.id]):
        resp = await script.post("tasks/batch", json={"action": "retry", "task_ids": ids}, headers=named)
        assert resp.status_code == 403 and resp.json()["detail"] == REFUSAL, resp.text
    assert len(await repo.list_tasks()) == 2  # 整批一个都没排
    resp = await script.post("tasks/batch", json={"action": "retry", "task_ids": [task.id]}, headers=_APPROVED)
    assert resp.status_code == 200 and resp.json()["submitted"] == 1, resp.text
    assert len(await repo.list_tasks()) == 3


@pytest.mark.asyncio(loop_scope="function")
@pytest.mark.parametrize("task_type", sorted(GUARDED_TASK_TYPES))
async def test_retrying_guarded_tasks_by_id_or_group_needs_the_user(
    script: AsyncClient, repo: Repository, stop_worker: None, task_type: TaskType
) -> None:
    """(Q430) 每一类会改片库或 115 的任务, 按号、按请求分组重试都要用户同意."""
    task = await repo.create_task(task_type, {"library_id": 1, "seen": []})
    assert task.id is not None and task.group_id is not None
    await repo.fail_queued_tasks(error="boom", task_ids=[task.id])
    for body in ({"task_ids": [task.id]}, {"group_id": task.group_id}):
        resp = await script.post("tasks/batch", json={"action": "retry", **body})
        assert resp.status_code == 403, (body, resp.text)
    assert len(await repo.list_tasks()) == 1


@pytest.mark.asyncio(loop_scope="function")
async def test_retry_that_requeues_nothing_guarded_needs_no_approval(
    script: AsyncClient, repo: Repository, stop_worker: None
) -> None:
    """放行检查只看真正要重排的: 排队中的受限任务不会被重试."""
    task = await repo.create_task(TaskType.DELETE, {"library_id": 1})
    assert task.id is not None
    resp = await script.post("tasks/batch", json={"action": "retry", "task_ids": [task.id]})
    assert resp.status_code == 200 and resp.json()["submitted"] == 0, resp.text
    assert [t.status for t in await repo.find_tasks(task_ids=[task.id])] == [TaskStatus.QUEUED]
