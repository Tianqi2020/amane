"""/tasks 端点测试"""

import asyncio
import io
import json
import threading
import zipfile
from pathlib import Path
from types import SimpleNamespace
from typing import TYPE_CHECKING, get_args
from unittest.mock import AsyncMock, Mock

import pytest
from pydantic import BaseModel

from amane.api.models.tasks import TaskResultPayload
from amane.api.routes import tasks as tasks_route
from amane.db.models import TaskStatus, TaskType
from amane.db.repository import Repository
from amane.enums import DownloadableResource
from amane.handlers import models as handler_models
from amane.observability.recorder import task_dir_for
from tests.helpers import finish_task, requires_symlink

if TYPE_CHECKING:
    from fastapi import FastAPI
    from httpx2 import AsyncClient


async def _listed(client: AsyncClient, action: str, status: str) -> list[int]:
    """(fork) 按筛选批量前先取当时的任务."""
    got = await client.get("tasks/batch/scope", params={"action": action, "status": status})
    return got.json()["ids"]


class TestListTasks:
    @pytest.mark.asyncio(loop_scope="function")
    async def test_list_empty(self, client: AsyncClient, stop_worker: None):
        empty = await client.get("tasks")
        assert empty.status_code == 200
        assert empty.json()["items"] == []
        assert empty.json()["total"] == 0


class TestSubmitTask:
    @pytest.mark.asyncio(loop_scope="function")
    async def test_submit_payloads_and_rejects(
        self, client: AsyncClient, repo: Repository, safe_path, seed_library: Repository, stop_worker: None
    ):
        """只验提交与校验; 独占 worker 以免后台任务与本用例的写并发抢 SQLite 写锁."""
        lib = await repo.create_library(name="t", path=str(safe_path), recursive=False, patterns=["*.mp4"])
        await repo.upsert_metadata(number="AP-1", actors=["Alice"])
        actors = await repo.get_actors_by_names(["Alice"])
        actor_id = actors[0].id
        assert actor_id is not None
        push = await client.post("tasks", json={"type": "actor_push", "actor_ids": [actor_id], "force": True})
        assert push.status_code == 202
        assert push.json()["payload"]["actor_ids"] == [actor_id]
        assert push.json()["payload"]["force"] is True
        assert (await client.post("tasks", json={"type": "actor_push", "actor_ids": "x"})).status_code == 422

        refresh = await client.post("tasks", json={"type": "refresh", "library_id": lib.id})
        assert refresh.status_code == 202
        payload = refresh.json()["payload"]
        assert payload["path"] == str(safe_path)
        assert payload["recursive"] is False
        assert payload["patterns"] == ["*.mp4"]
        assert payload["library_id"] == lib.id
        assert payload["scan"] == ["add"]
        assert payload["scrape"] == ["pending"]
        assert sorted(payload["use_cache"]) == ["metadata", "trans"]

        overridden = await client.post(
            "tasks", json={"type": "refresh", "library_id": lib.id, "recursive": False, "scan": ["remove"]}
        )
        assert overridden.status_code == 202
        assert overridden.json()["payload"]["scan"] == ["remove"]

        org = await client.post("tasks", json={"type": "organize", "library_id": lib.id})
        assert org.status_code == 202
        # 不快照库设置: 去向库在任务执行时才确定.
        assert org.json()["payload"]["write_nfo"] is None
        assert org.json()["payload"]["copy_resources"] is None
        assert "recursive" not in org.json()["payload"]
        assert "patterns" not in org.json()["payload"]

        lib2 = await repo.create_library(name="o", path=str(safe_path / "o"), write_nfo=True)
        (safe_path / "o").mkdir()
        over_org = await client.post(
            "tasks",
            json={"type": "organize", "library_id": lib2.id, "write_nfo": False, "copy_resources": ["thumb", "poster"]},
        )
        assert over_org.json()["payload"]["write_nfo"] is False
        assert over_org.json()["payload"]["copy_resources"] == ["thumb", "poster"]

        lib3 = await repo.create_library(
            name="i",
            path=str(safe_path / "i"),
            write_nfo=False,
            copy_resources=[DownloadableResource.thumb],
        )
        (safe_path / "i").mkdir()
        inherited = await client.post("tasks", json={"type": "organize", "library_id": lib3.id})
        assert inherited.json()["payload"]["write_nfo"] is None
        assert inherited.json()["payload"]["copy_resources"] is None

        scrape = await client.post("tasks", json={"type": "scrape", "number": "MIDV-123"})
        assert scrape.status_code == 202
        assert scrape.json()["payload"]["number"] == "MIDV-123"
        assert sorted(scrape.json()["payload"]["use_cache"]) == ["metadata", "trans"]
        assert scrape.json()["payload"]["content_type"] == "censored"
        for number, expected in (
            ("FC2-PPV-1234567", "fc2"),
            ("vixen.23.04.15", "western"),
            ("MD-0123", "chinese"),
            ("MIDV-123", "censored"),
            ("VIDEO", "western"),
        ):
            inferred = await client.post("tasks", json={"type": "scrape", "number": number})
            assert inferred.json()["payload"]["content_type"] == expected
        forced = await client.post(
            "tasks", json={"type": "scrape", "number": "FC2-PPV-1234567", "content_type": "censored"}
        )
        assert forced.json()["payload"]["content_type"] == "censored"

        media = await seed_library.create_media_file(library_id=1, path="/media/里番/MD-0123.mp4")
        assert media.id is not None
        hentai = await client.post("tasks", json={"type": "scrape", "media_id": media.id})
        assert hentai.json()["payload"]["content_type"] == "hentai"
        await seed_library.update_media_file(media.id, number="MIDV-123")
        cached = await client.post("tasks", json={"type": "scrape", "media_id": media.id, "use_cache": ["trans"]})
        assert cached.json()["payload"]["use_cache"] == ["trans"]

        override = await client.post("tasks", json={"type": "scrape", "media_id": media.id, "number": "MIDV-123"})
        assert override.status_code == 202
        assert override.json()["payload"]["number"] == "MIDV-123"
        assert override.json()["payload"]["media_file_id"] == media.id
        assert override.json()["payload"]["content_type"] == "censored"
        forced_override = await client.post(
            "tasks",
            json={
                "type": "scrape",
                "media_id": media.id,
                "number": "MIDV-123",
                "content_type": "western",
            },
        )
        assert forced_override.json()["payload"]["content_type"] == "western"
        blank = await client.post("tasks", json={"type": "scrape", "media_id": media.id, "number": "   "})
        assert blank.status_code == 202
        assert blank.json()["payload"]["number"] == "MIDV-123"  # (fork) 库里改过的番号优先于文件名
        assert blank.json()["payload"]["content_type"] == "censored"
        unnamed = await seed_library.create_media_file(library_id=1, path="/media/【中字】.mp4")
        assert unnamed.id is not None
        refused = await client.post("tasks", json={"type": "scrape", "media_id": unnamed.id})
        assert refused.status_code == 422
        missing = await client.post("tasks", json={"type": "scrape", "media_id": 9999, "number": "MIDV-123"})
        assert missing.status_code == 404
        assert (await client.post("tasks", json={"type": "scrape", "number": "   "})).status_code == 422

        cleanup = await client.post("tasks", json={"type": "cleanup"})
        assert cleanup.status_code == 202
        assert cleanup.json()["payload"]["remove_missing_files"] is True
        custom = await client.post(
            "tasks", json={"type": "cleanup", "remove_missing_files": False, "remove_unreferenced_resources": False}
        )
        assert custom.json()["payload"]["remove_missing_files"] is False
        upscale = await client.post("tasks", json={"type": "upscale", "limit": 10})
        assert upscale.status_code == 202
        assert upscale.json()["payload"]["limit"] == 10

        assert (await client.post("tasks", json={"type": "unknown"})).status_code == 422
        assert (await client.post("tasks", json={"library_id": 1})).status_code == 422
        assert (await client.post("tasks", json={"type": "refresh"})).status_code == 422
        assert (await client.post("tasks", json={"type": "refresh", "library_id": 9999})).status_code == 404
        assert (await client.post("tasks", json={"type": "organize", "library_id": 9999})).status_code == 404
        # 已移除的类型不再被接受; 删除只认后端产出的清单标识.
        assert (await client.post("tasks", json={"type": "trash", "library_id": lib.id})).status_code == 422
        assert (await client.post("tasks", json={"type": "delete", "library_id": lib.id})).status_code == 422
        assert (
            await client.post("tasks", json={"type": "delete", "library_id": lib.id, "inventory_id": "nope"})
        ).status_code == 202
        assert (await client.post("tasks", json={"type": "scan_invalid", "library_id": 9999})).status_code == 404
        ids_and_path = await client.post(
            "tasks", json={"type": "organize", "library_id": lib.id, "path": str(safe_path), "media_file_ids": [1]}
        )
        assert ids_and_path.status_code == 422
        other_lib = await repo.create_library(name="x", path=str(safe_path / "x"))
        (safe_path / "x").mkdir()
        assert other_lib.id is not None
        foreign = await repo.create_media_file(library_id=other_lib.id, path=str(safe_path / "x" / "a.mp4"))
        assert foreign.id is not None
        foreign_ids = await client.post(
            "tasks", json={"type": "organize", "library_id": lib.id, "media_file_ids": [foreign.id]}
        )
        assert foreign_ids.status_code == 422

        schema = await client.get("tasks/schema")
        assert schema.status_code == 200
        covered = set(schema.json()["discriminator"]["mapping"].keys())
        # 撤回与弃置任务只经各自的端点提交, 不进通用提交入口.
        missing = (
            set(TaskType)
            - covered
            - {
                TaskType.TEST_MODE_UNDO,
                TaskType.DISCARD,
                TaskType.DISCARD_RESTORE,
                TaskType.DISCARD_MOVIE_NFO,
                TaskType.DISCARD_DATA_PACK,
                TaskType.SOURCES_BACKFILL,
                TaskType.SOURCES_PAGES_CHECK,  # 只经 /sources/pages-check 提交
                TaskType.LINEAGE_BACKFILL,  # 只经 /lineage/backfill 提交
                TaskType.OUTPUTS_CHECK,
                TaskType.NFO_FIELD_SYNC,
                TaskType.PERFORMER_FLAG_SYNC,
                TaskType.PERFORMER_FLAG_RECOMPUTE,
                TaskType.COMPILATION_SYNC,  # 只经 /compilations/sync 提交
                TaskType.JAVLIBRARY_SYNC,
                TaskType.JAVLIBRARY_WANT,  # 只经 /downloads 提交 (系统自动排)
                TaskType.FORUM_SEARCH,
                TaskType.FILE_MARKS,
                TaskType.REVIEW_REJUDGE,
                TaskType.RECOMPUTE,  # 只经 /recompute 提交
                TaskType.OUTPUTS_STALE_CHECK,  # 只经 /outputs/stale-check 提交
                TaskType.NAME_LOCALIZE,  # 只经 /localized-names/generate 提交
                TaskType.TRANSCODE_REPLACE,  # 只经 /transcode/replace 提交
                TaskType.CLOUD115_SCAN,  # 只经 /cloud115/scan 提交
                TaskType.CLOUD115_APPLY,  # 只经 /cloud115/apply 与 /cloud115/batches/{batch}/undo 提交
                TaskType.SOURCE_GAP_SCAN,  # (fork) 程序自己排, 或经 /online-backfill/nosource/rescan
            }
        )
        assert not missing, f"TaskSubmission missing: {missing}. Add submission model to TaskSubmission union."

    @pytest.mark.asyncio(loop_scope="function")
    async def test_submit_actor_dup_merge_needs_confirmation_but_dry_run_does_not(
        self, client: AsyncClient, stop_worker: None
    ):
        # 默认预演: 空请求只出预演, 不合并 (监视线程复核要求: 改数据的任务默认不真跑).
        default = await client.post("tasks", json={"type": "actor_dup_merge"})
        assert default.status_code == 202
        assert default.json()["type"] == "actor_dup_merge" and default.json()["payload"] == {
            "dry_run": True,
            "sync_nfo": True,  # 用户发起的: 合并后照设置同步 NFO
        }

        refused = await client.post("tasks", json={"type": "actor_dup_merge", "dry_run": False})
        assert refused.status_code == 422

        real = await client.post("tasks", json={"type": "actor_dup_merge", "dry_run": False, "confirm_all": True})
        assert real.status_code == 202 and real.json()["payload"] == {"dry_run": False, "sync_nfo": True}

    @pytest.mark.asyncio(loop_scope="function")
    @pytest.mark.parametrize(
        ("body", "priority"),
        [
            ({"type": "actor_dup_merge"}, 1),  # 用户手动发起的管理类任务: 比普通刮削 (0) 高一级, 不排在刮削队尾 (Q224)
            ({"type": "nfo_tag_repair", "confirm_all": True}, 1),
            ({"type": "genre_canonicalize", "dry_run": True}, 1),
            ({"type": "semantic_benchmark"}, 0),  # 不在管理类清单里的照旧
        ],
    )
    async def test_manual_management_task_priority(
        self, client: AsyncClient, stop_worker: None, body: dict[str, object], priority: int
    ):
        response = await client.post("tasks", json=body)
        assert response.status_code == 202
        assert response.json()["priority"] == priority

    @pytest.mark.parametrize(
        ("task_type", "expected"),
        [
            (TaskType.REVIEW_REJUDGE, 1),
            (TaskType.FACET_DEDUP, 1),
            (TaskType.SCRAPE, 0),
            (TaskType.ORGANIZE, 0),
            (TaskType.ACTOR_SCRAPE, 0),
        ],
    )
    def test_submission_priority(self, task_type: TaskType, expected: int):
        from amane.api.support.task_resolve import submission_priority

        assert submission_priority(task_type) == expected

    @pytest.mark.asyncio(loop_scope="function")
    async def test_submit_nfo_tag_repair(self, client: AsyncClient, stop_worker: None):
        response = await client.post("tasks", json={"type": "nfo_tag_repair", "confirm_all": True})

        assert response.status_code == 202
        body = response.json()
        assert body["type"] == "nfo_tag_repair"
        assert body["payload"] == {}

    @pytest.mark.asyncio(loop_scope="function")
    async def test_submit_genre_canonicalize(self, client: AsyncClient, stop_worker: None):
        response = await client.post("tasks", json={"type": "genre_canonicalize", "dry_run": True, "tags": ["羞辱"]})

        assert response.status_code == 202
        body = response.json()
        assert body["type"] == "genre_canonicalize"
        assert body["payload"] == {"dry_run": True, "use_llm": True, "tags": ["羞辱"], "sync_nfo": True}

    @pytest.mark.asyncio(loop_scope="function")
    async def test_wrapped_payload_is_rejected_not_defaulted(self, client: AsyncClient, stop_worker: None):
        """参数错包一层 payload: 未知键 422, 不能落成默认值 (真跑全库)."""
        response = await client.post(
            "tasks",
            json={"type": "genre_canonicalize", "payload": {"dry_run": True, "use_llm": False, "tags": ["羞辱"]}},
        )

        assert response.status_code == 422
        assert any(e["type"] == "extra_forbidden" for e in response.json()["detail"])
        assert (await client.get("tasks")).json()["total"] == 0

    @pytest.mark.asyncio(loop_scope="function")
    @pytest.mark.parametrize("task_type", ["refresh", "cleanup", "semantic_benchmark", "facet_dedup", "series_refresh"])
    async def test_unknown_field_is_rejected_for_any_type(self, client: AsyncClient, stop_worker: None, task_type: str):
        body: dict[str, object] = {"type": task_type, "no_such_field": 1}
        if task_type == "refresh":
            body["library_id"] = 1
        if task_type == "facet_dedup":
            body["kind"] = "tag"
        response = await client.post("tasks", json=body)
        assert response.status_code == 422

    @pytest.mark.asyncio(loop_scope="function")
    @pytest.mark.parametrize(
        "body",
        [
            {"type": "genre_canonicalize"},
            {"type": "genre_canonicalize", "dry_run": False, "use_llm": False},
            {"type": "facet_names_sync"},
            {"type": "tag_translate_leftover"},
            {"type": "tag_translation_repair"},
            {"type": "nfo_tag_repair"},
        ],
    )
    async def test_whole_library_real_run_requires_confirm_all(
        self, client: AsyncClient, stop_worker: None, body: dict[str, object]
    ):
        response = await client.post("tasks", json=body)

        assert response.status_code == 422
        assert "confirm_all" in json.dumps(response.json(), ensure_ascii=False)
        assert (await client.get("tasks")).json()["total"] == 0

    @pytest.mark.asyncio(loop_scope="function")
    @pytest.mark.parametrize(
        "body",
        [
            {"type": "genre_canonicalize", "dry_run": True},
            {"type": "facet_names_sync", "dry_run": True},
            {"type": "tag_translate_leftover", "dry_run": True},
            {"type": "genre_canonicalize", "tags": ["羞辱"], "use_llm": False},
            {"type": "facet_names_sync", "revert_task_id": 9896},
        ],
    )
    async def test_dry_run_or_scoped_run_needs_no_confirm(
        self, client: AsyncClient, stop_worker: None, body: dict[str, object]
    ):
        response = await client.post("tasks", json=body)

        assert response.status_code == 202
        assert "confirm_all" not in response.json()["payload"]

    @pytest.mark.asyncio(loop_scope="function")
    @pytest.mark.parametrize(
        "body",
        [
            {"type": "genre_canonicalize", "confirm_all": True},
            {"type": "facet_names_sync", "confirm_all": True},
            {"type": "tag_translate_leftover", "confirm_all": True},
            {"type": "tag_translation_repair", "confirm_all": True},
        ],
    )
    async def test_confirmed_whole_library_run_is_submitted(
        self, client: AsyncClient, stop_worker: None, body: dict[str, object]
    ):
        response = await client.post("tasks", json=body)

        assert response.status_code == 202
        assert response.json()["type"] == body["type"]
        assert "confirm_all" not in response.json()["payload"]

    @pytest.mark.asyncio(loop_scope="function")
    async def test_actor_push_force_for_all_actors_requires_confirm_all(self, client: AsyncClient, stop_worker: None):
        refused = await client.post("tasks", json={"type": "actor_push", "force": True})
        assert refused.status_code == 422
        assert "confirm_all" in json.dumps(refused.json(), ensure_ascii=False)
        for body in (
            {"type": "actor_push"},
            {"type": "actor_push", "force": True, "actor_ids": [1]},
            {"type": "actor_push", "force": True, "confirm_all": True},
        ):
            assert (await client.post("tasks", json=body)).status_code == 202

    @pytest.mark.asyncio(loop_scope="function")
    async def test_outer_request_models_reject_unknown_fields(self, client: AsyncClient, stop_worker: None):
        assert (await client.post("tasks/retranslate", json={"dry_run": True, "typo": 1})).status_code == 422
        whole = await client.post("tasks/retranslate", json={})
        assert whole.status_code == 422 and "confirm_all" in json.dumps(whole.json(), ensure_ascii=False)
        assert (await client.post("tasks/retranslate", json={"library_id": 1})).status_code == 200
        batch = await client.post(
            "tasks/batch/submit", json={"submissions": [{"type": "semantic_benchmark"}], "payload": {}}
        )
        assert batch.status_code == 422
        assert (await client.patch("schedules/1", json={"name": "x", "typo": 1})).status_code == 422

    @pytest.mark.asyncio(loop_scope="function")
    async def test_batch_submit_applies_the_same_checks(self, client: AsyncClient, stop_worker: None):
        response = await client.post("tasks/batch/submit", json={"submissions": [{"type": "genre_canonicalize"}]})
        assert response.status_code == 422

    @pytest.mark.asyncio(loop_scope="function")
    async def test_batch_submit_gives_management_tasks_the_same_priority_as_single(
        self, client: AsyncClient, repo: Repository, stop_worker: None
    ):
        submission = {"type": "genre_canonicalize", "dry_run": True, "tags": ["羞辱"]}
        response = await client.post("tasks/batch/submit", json={"submissions": [submission]})

        assert response.status_code == 202
        (task_id,) = response.json()["task_ids"]
        task = await repo.get_task(task_id)
        assert task is not None and task.priority == 1

    @pytest.mark.asyncio(loop_scope="function")
    async def test_submit_semantic_benchmark(self, client: AsyncClient, stop_worker: None):
        response = await client.post("tasks", json={"type": "semantic_benchmark"})

        assert response.status_code == 202
        body = response.json()
        assert body["type"] == "semantic_benchmark"
        assert body["payload"] == {}

    @pytest.mark.asyncio(loop_scope="function")
    async def test_submit_organize_creates_new_when_active(
        self, client: AsyncClient, repo: Repository, safe_path, stop_worker: None
    ):
        lib = await repo.create_library(name="t", path=str(safe_path))
        first = await client.post("tasks", json={"type": "organize", "library_id": lib.id})
        second = await client.post("tasks", json={"type": "organize", "library_id": lib.id, "write_nfo": False})
        assert first.status_code == 202
        assert second.status_code == 202
        assert first.json()["id"] != second.json()["id"]
        listed = await repo.list_tasks(task_types=[TaskType.ORGANIZE])
        assert len(listed) == 2


class TestGetTask:
    @pytest.mark.asyncio(loop_scope="function")
    async def test_get_and_titles(self, client: AsyncClient, repo: Repository, stop_worker: None):
        task = await repo.create_task(task_type=TaskType.SCRAPE, payload={"n": "ABC-001", "number": "MIDV-123"})
        resp = await client.get(f"tasks/{task.id}")
        assert resp.status_code == 200
        assert resp.json()["payload"]["n"] == "ABC-001"
        assert resp.json()["title"] == "MIDV-123"
        assert (await client.get("tasks/9999")).status_code == 404

        await repo.upsert_metadata(number="T-1", actors=["Taro"])
        actors = (await client.get("facets/actor")).json()["items"]
        actor_id = next(a["id"] for a in actors if a["name"] == "Taro")
        scrape = await client.post("tasks", json={"type": "actor_scrape", "actor_id": actor_id})
        assert scrape.status_code == 202
        assert scrape.json()["title"] == "Taro"
        listed = await client.get("tasks")
        assert any(i["title"] == "MIDV-123" for i in listed.json()["items"])
        cleanup = await repo.create_task(task_type=TaskType.CLEANUP, payload={})
        assert (await client.get(f"tasks/{cleanup.id}")).json()["title"] is None


class TestBatchTasks:
    """POST /tasks/batch 接线. 计数/跳过链/重试见 tests/db/test_task_batch.py."""

    @pytest.mark.asyncio(loop_scope="function")
    async def test_batch_http(self, client: AsyncClient, repo: Repository, stop_worker: None):
        assert (
            await client.post("tasks/batch", json={"action": "delete", "task_ids": [1], "status": ["done"]})
        ).status_code == 422

        t = await repo.create_task(task_type=TaskType.SCRAPE, payload={})
        assert t.id is not None
        await finish_task(repo, t.id)
        deleted = await client.post("tasks/batch", json={"action": "delete", "task_ids": [t.id, 999_999]})
        assert deleted.status_code == 200
        assert deleted.json()["affected"] == 1
        assert deleted.json()["missing"] == 1

        queued = await repo.create_task(task_type=TaskType.CLEANUP, payload={})
        assert queued.id is not None
        cancelled = await client.post("tasks/batch", json={"action": "cancel", "task_ids": [queued.id]})
        assert cancelled.status_code == 200
        assert cancelled.json()["affected"] == 1

        assert (await repo.get_task(queued.id)).error == "已由用户取消"  # type: ignore[union-attr]  # 不传 by 与原来一样

        failed = await repo.create_task(task_type=TaskType.SCRAPE, payload={"number": "X"})
        assert failed.id is not None
        await repo.fail_task(failed.id, error="x")
        retried = await client.post("tasks/batch", json={"action": "retry", "task_ids": [failed.id]})
        assert retried.status_code == 200
        assert retried.json()["submitted"] == 1
        assert retried.json()["skipped_permanent"] == 0

    @pytest.mark.asyncio(loop_scope="function")
    async def test_batch_cancel_by_system_writes_system_text(  # (fork)
        self, client: AsyncClient, repo: Repository, stop_worker: None
    ):
        a = await repo.create_task(task_type=TaskType.CLEANUP, payload={})
        b = await repo.create_task(task_type=TaskType.CLEANUP, payload={})
        c = await repo.create_task(task_type=TaskType.CLEANUP, payload={})
        assert a.id is not None and b.id is not None and c.id is not None
        resp = await client.post(
            "tasks/batch", json={"action": "cancel", "task_ids": [a.id], "by": "system", "reason": "改为逐个提交"}
        )
        assert resp.json()["affected"] == 1
        assert (await repo.get_task(a.id)).error == "已由系统取消（改为逐个提交）"  # type: ignore[union-attr]
        resp = await client.post("tasks/batch", json={"action": "cancel", "task_ids": [b.id], "by": "system"})
        assert resp.json()["affected"] == 1
        assert (await repo.get_task(b.id)).error == "已由系统取消"  # type: ignore[union-attr]
        # 按筛选批量取消同样生效; by=user 显式传也照旧.
        resp = await client.post(
            "tasks/batch",
            json={
                "action": "cancel",
                "status": ["queued"],
                "by": "user",
                "seen_ids": await _listed(client, "cancel", "queued"),
            },
        )
        assert resp.json()["affected"] == 1
        assert (await repo.get_task(c.id)).error == "已由用户取消"  # type: ignore[union-attr]
        assert (
            await client.post("tasks/batch", json={"action": "cancel", "task_ids": [1], "by": "bot"})
        ).status_code == 422

    @pytest.mark.asyncio(loop_scope="function")
    @pytest.mark.parametrize("action", ["cancel", "retry", "delete"])
    @pytest.mark.parametrize(
        "body",
        [
            {},
            {"ids": [1]},
            {"taskids": [1]},
            {"task_id": [1]},
            {"task_ids": []},
            {"task_ids": None},
            {"status": ["queued"], "task_Ids": [1]},
        ],
    )
    async def test_batch_without_a_valid_scope_touches_nothing(  # (fork, Q404, Q582)
        self, client: AsyncClient, repo: Repository, stop_worker: None, action: str, body: dict
    ):
        # 失败的那条给 retry / delete, 排队的那条给 cancel
        failed = await repo.create_task(task_type=TaskType.CLEANUP, payload={})
        assert failed.id is not None
        await repo.fail_queued_tasks(error="boom", task_ids=[failed.id])
        queued = await repo.create_task(task_type=TaskType.CLEANUP, payload={})
        assert queued.id is not None
        assert (await client.post("tasks/batch", json={"action": action, **body})).status_code == 422
        assert {t.id: t.status for t in await repo.list_tasks()} == {failed.id: "failed", queued.id: "queued"}

    @pytest.mark.asyncio(loop_scope="function")
    async def test_batch_cancel_from_a_script_is_not_recorded_as_the_user(  # (fork, Q404)
        self, client: AsyncClient, repo: Repository, stop_worker: None
    ):
        queued = await repo.create_task(task_type=TaskType.CLEANUP, payload={})
        assert queued.id is not None
        body = {"action": "cancel", "task_ids": [queued.id]}
        resp = await client.post("tasks/batch", json=body, headers={"X-Amane-Operator": "sync-script"})
        assert resp.json()["affected"] == 1
        assert (await repo.get_task(queued.id)).error == "已由系统取消"  # type: ignore[union-attr]

    @pytest.mark.asyncio(loop_scope="function")
    async def test_retry_markers_exposed_and_stripped(  # (fork)
        self, client: AsyncClient, repo: Repository, stop_worker: None
    ):
        """列表 / 详情给出 retried_by 与 error_kind; 内部标记键不混进按类型的结果载荷."""
        gone = await repo.create_task(task_type=TaskType.ACTOR_SCRAPE, payload={"actor_id": 439})
        assert gone.id is not None
        await repo.fail_task(gone.id, error="演员 439 不存在", result={"_error_kind": "target_missing"})
        failed = await repo.create_task(task_type=TaskType.SCRAPE, payload={"number": "X"})
        assert failed.id is not None
        await repo.fail_task(failed.id, error="x")

        body = (await client.post("tasks/batch", json={"action": "retry", "task_ids": [gone.id, failed.id]})).json()
        assert body["submitted"] == 1 and body["skipped_permanent"] == 1 and body["skipped"] == 1
        new_id = body["task_ids"][0]

        items = {i["id"]: i for i in (await client.get("tasks")).json()["items"]}
        assert items[gone.id]["error_kind"] == "target_missing" and items[gone.id]["retried_by"] is None
        assert items[failed.id]["retried_by"] == new_id and items[failed.id]["error_kind"] is None
        detail = (await client.get(f"tasks/{gone.id}")).json()
        assert detail["error_kind"] == "target_missing" and detail["result"] is None

    @pytest.mark.asyncio(loop_scope="function")
    async def test_list_pending_descendants_and_delete_skip_reasons(
        self, client: AsyncClient, repo: Repository, stop_worker: None
    ):
        parent = await repo.create_task(task_type=TaskType.REFRESH, payload={"library_id": 1})
        claimed = await repo.claim_next_task()
        assert claimed is not None and parent.id is not None and claimed.id == parent.id
        await repo.complete_task_with_followups(
            parent.id, result={}, followups=[("scrape:a", TaskType.SCRAPE, {"number": "A-1"}, 0)]
        )
        listed = await client.get("tasks")
        item = next(i for i in listed.json()["items"] if i["id"] == parent.id)
        assert item["status"] == "done"
        assert item["pending_descendants"] == 1
        assert item["failed_descendants"] == 0

        cleared = await client.post(
            "tasks/batch",
            json={"action": "delete", "status": ["done"], "seen_ids": await _listed(client, "delete", "done")},
        )
        body = cleared.json()
        assert body["affected"] == 0
        assert body["skipped"] == 1
        assert body["skipped_pending_descendants"] == 1
        assert body["skipped_status"] == 0


class TestTaskWorker:
    """GET/POST /tasks/worker — 暂停领队, 不取消运行中任务."""

    @pytest.mark.asyncio(loop_scope="function")
    async def test_pause_resume(self, client: AsyncClient, app: FastAPI):
        resp = await client.get("tasks/worker")
        assert resp.status_code == 200
        assert resp.json()["paused"] is False
        paused = await client.post("tasks/worker/pause")
        assert paused.json()["paused"] is True
        assert app.state.runtime.worker.is_paused is True
        resumed = await client.post("tasks/worker/resume")
        assert resumed.json()["paused"] is False
        assert app.state.runtime.worker.is_paused is False


class TestTaskResult:
    """GET /tasks/{id}: 结果按任务类型判别; 列表与子任务不带重字段."""

    @pytest.mark.asyncio(loop_scope="function")
    async def test_detail_result_is_typed(self, client: AsyncClient, repo: Repository, stop_worker: None):
        """结果按类型判别, 原样回读; 整张表在同一个 lifespan 内跑完."""
        cases: list[tuple[TaskType, dict[str, object]]] = [
            (
                TaskType.SCRAPE,
                {
                    "type": "scrape",
                    "metadata_id": 17,
                    "field_sources": {"title": "dmm"},
                    "failed_sites": ["javdb"],
                    "skipped_by_prefix": [],
                    "fallback_sites": [],
                    "fallback_hits": [],
                    "outcomes": [
                        {
                            "site": "dmm",
                            "outcome": "ok",
                            "reason": None,
                            "http_status": None,
                            "detail": None,
                            "detail_truncated": False,
                            "fallback_route": False,
                        },
                        {
                            "site": "javdb",
                            "outcome": "failed",
                            "reason": "not_found",
                            "http_status": 404,
                            "detail": None,
                            "detail_truncated": False,
                            "fallback_route": False,
                        },
                    ],
                },
            ),
            (
                TaskType.ORGANIZE,
                {
                    "type": "organize",
                    "organized": 1,
                    "misfit": 2,
                    "skipped": 0,
                    "conflicted": 1,
                    "failed": 0,
                    "already_organized": 0,
                    "pruned_dirs": 0,
                    "legacy_cleaned": 0,
                    "legacy_cleanup_problems": 0,
                    "nfo_extra_backups": 0,
                    "cancelled_after_finish": False,
                    "conflicts": [
                        {
                            "path": "/lib/incoming/NSFS-039.mp4",
                            "target": "/lib/Studio/NSFS-039/NSFS-039.mp4",
                            "reason": "target_exists",
                            "detail": "",
                        }
                    ],
                },
            ),
            (
                TaskType.SCRAPE,
                {
                    "type": "scrape",
                    "metadata_id": None,
                    "field_sources": {},
                    "failed_sites": ["javdb"],
                    "skipped_by_prefix": [],
                    "fallback_sites": [],
                    "fallback_hits": [],
                    "outcomes": [],
                },
            ),
            (
                TaskType.REFRESH,
                {
                    "type": "refresh",
                    "added": 2,
                    "removed": 0,
                    "scrape": 1,
                    "file_marks": 0,
                    "file_marks_deferred": 0,
                    "kept_missing": 0,
                    "duplicates": 0,
                },
            ),
            (
                TaskType.ACTOR_SCRAPE,
                {
                    "type": "actor_scrape",
                    "actor_id": 9,
                    "field_sources": {},
                    "failed_sites": [],
                    "image_count": 1,
                    "outcomes": [],
                },
            ),
        ]

        for task_type, result in cases:
            task = await repo.create_task(task_type=task_type, payload={})
            assert task.id is not None
            await finish_task(repo, task.id, result)

            body = (await client.get(f"tasks/{task.id}")).json()
            assert body["result"] == result
            assert body["result"]["type"] == task_type

    @pytest.mark.asyncio(loop_scope="function")
    async def test_detail_result_unreadable_is_empty(self, client: AsyncClient, repo: Repository, stop_worker: None):
        """旧行与坏数据读不出来时置空, 端点不失败; 整张表在同一个 lifespan 内跑完."""
        stored_cases: list[dict[str, object] | None] = [
            None,
            {"metadata_id": 17, "field_sources": {}, "failed_sites": []},
            {
                "type": "scrape",
                "metadata_id": 17,
                "field_sources": {},
                "failed_sites": [],
                "outcomes": [{"site": "dmm", "outcome": "nope"}],
            },
            {"type": "scrape", "metadata_id": 17},
            {"type": "nope", "metadata_id": 17, "field_sources": {}, "failed_sites": []},
        ]

        for stored in stored_cases:
            task = await repo.create_task(task_type=TaskType.SCRAPE, payload={"number": "SSIS-497"})
            assert task.id is not None
            await finish_task(repo, task.id, stored)

            resp = await client.get(f"tasks/{task.id}")
            assert resp.status_code == 200
            assert resp.json()["result"] is None

    @pytest.mark.asyncio(loop_scope="function")
    async def test_failed_task_keeps_result_payload(self, client: AsyncClient, repo: Repository, stop_worker: None):
        """失败任务的站点明细照样能读: 刮削失败时界面靠它解释原因."""
        task = await repo.create_task(task_type=TaskType.SCRAPE, payload={"number": "SSIS-497"})
        assert task.id is not None
        await repo.claim_next_task()
        await repo.fail_task(
            task.id,
            error="未找到 SSIS-497 的元数据",
            result={
                "type": "scrape",
                "metadata_id": None,
                "field_sources": {},
                "failed_sites": ["javdb"],
                "outcomes": [
                    {
                        "site": "javdb",
                        "outcome": "failed",
                        "reason": "not_found",
                        "http_status": 404,
                        "detail": None,
                        "detail_truncated": False,
                    }
                ],
            },
        )

        body = (await client.get(f"tasks/{task.id}")).json()
        assert body["status"] == "failed"
        assert body["error"] == "未找到 SSIS-497 的元数据"
        assert body["result"]["type"] == "scrape"
        assert [row["site"] for row in body["result"]["outcomes"]] == ["javdb"]

    def test_result_union_covers_every_task_type(self):
        """判别联合与结果模型必须覆盖全部任务类型: 漏一个, 该类型的详情会静默置空."""
        members = get_args(get_args(TaskResultPayload)[0])
        assert members, "联合成员为空"
        labels = {get_args(member.model_fields["type"].annotation)[0] for member in members}
        declared = {
            get_args(obj.model_fields["type"].annotation)[0]
            for obj in vars(handler_models).values()
            if isinstance(obj, type) and issubclass(obj, BaseModel) and obj.__name__.endswith("Result")
        }

        assert declared == set(TaskType)
        assert labels == declared

    @pytest.mark.asyncio(loop_scope="function")
    async def test_detail_result_type_mismatch_is_empty(self, client: AsyncClient, repo: Repository, stop_worker: None):
        """结果成员的类型与任务类型不一致时置空."""
        task = await repo.create_task(task_type=TaskType.ORGANIZE, payload={"library_id": 1})
        assert task.id is not None
        await finish_task(repo, task.id, {"type": "refresh", "added": 1, "removed": 0, "scrape": 0})

        body = (await client.get(f"tasks/{task.id}")).json()
        assert body["result"] is None

    @pytest.mark.asyncio(loop_scope="function")
    async def test_list_omits_payload_and_result(self, client: AsyncClient, repo: Repository, stop_worker: None):
        """列表不带 payload 与 result, 展开时再取详情."""
        task = await repo.create_task(task_type=TaskType.REFRESH, payload={"library_id": 3})
        assert task.id is not None
        await finish_task(repo, task.id, {"type": "refresh", "added": 1, "removed": 0, "scrape": 0})

        item = (await client.get("tasks")).json()["items"][0]
        assert "payload" not in item
        assert "result" not in item

        detail = (await client.get(f"tasks/{task.id}")).json()
        assert detail["payload"] == task.payload
        assert detail["result"]["type"] == "refresh"

        # 子任务列表同样只给精简形状.
        parent = await repo.create_task(task_type=TaskType.REFRESH, payload={"library_id": 3})
        assert parent.id is not None
        claimed = await repo.claim_next_task()
        assert claimed is not None and claimed.id == parent.id
        await repo.complete_task_with_followups(
            parent.id,
            result={"type": "refresh", "added": 0, "removed": 0, "scrape": 0},
            followups=[("scrape:1", TaskType.SCRAPE, {"number": "MIDV-123"}, 0)],
        )

        child = (await client.get(f"tasks/{parent.id}/children")).json()["items"][0]
        assert "payload" not in child
        assert "result" not in child


class TestTaskChain:
    """GET /tasks 装饰 child_count; /children 的 JSON. 链语义见 tests/db/test_task_links.py."""

    @pytest.mark.asyncio(loop_scope="function")
    async def test_chain_http(self, client: AsyncClient, repo: Repository, stop_worker: None):
        parent = await repo.create_task(task_type=TaskType.REFRESH, payload={"library_id": 1})
        assert parent.id is not None
        claimed = await repo.claim_next_task()
        assert claimed is not None and claimed.id == parent.id
        assert claimed.id is not None
        children = await repo.complete_task_with_followups(
            claimed.id,
            result={},
            followups=[
                ("scrape:1", TaskType.SCRAPE, {"number": "MIDV-123"}, 0),
                ("scrape:2", TaskType.SCRAPE, {"number": "MIDV-124"}, 0),
            ],
        )
        child_ids = {c.id for c in children}
        standalone = await repo.create_task(task_type=TaskType.CLEANUP, payload={})
        assert standalone.id is not None

        listed = await client.get("tasks")
        by_id = {item["id"]: item for item in listed.json()["items"]}
        assert parent.id in by_id
        assert child_ids.isdisjoint(by_id)
        assert by_id[parent.id]["child_count"] == 2
        assert by_id[parent.id]["child_status"]["queued"] == 2
        assert by_id[standalone.id]["child_count"] == 0

        by_root = await client.get(f"tasks?root_task_id={parent.id}")
        assert {item["id"] for item in by_root.json()["items"]} == {parent.id, *child_ids}

        kids = await client.get(f"tasks/{parent.id}/children")
        assert {item["id"] for item in kids.json()["items"]} == child_ids
        assert kids.json()["total"] == 2
        assert {item["link_key"] for item in kids.json()["items"]} == {"scrape:1", "scrape:2"}

        page = await client.get(f"tasks/{parent.id}/children?limit=1&offset=0")
        assert len(page.json()["items"]) == 1
        assert page.json()["total"] == 2
        assert (await client.get("tasks/9999/children")).status_code == 404


class TestTaskRecord:
    """GET /tasks/{id}/record - 导出任务记录"""

    @pytest.mark.asyncio(loop_scope="function")
    async def test_record_queued_rejected(self, client: AsyncClient, repo: Repository, stop_worker: None):
        assert (await client.get("tasks/9999/record")).status_code == 404
        task = await repo.create_task(task_type=TaskType.SCRAPE, payload={"number": "SSIS-497"})
        resp = await client.get(f"tasks/{task.id}/record")
        assert resp.status_code == 409

    @pytest.mark.asyncio(loop_scope="function")
    async def test_record_after_finished_task(self, client: AsyncClient, safe_path: Path):
        scan_dir = safe_path / "record_videos"
        scan_dir.mkdir()
        lib = (await client.post("libraries", json={"path": str(scan_dir)})).json()
        resp = await client.post("tasks", json={"type": "refresh", "library_id": lib["id"], "scan": ["add"]})
        task_id = resp.json()["id"]

        for _ in range(50):
            check = await client.get(f"tasks/{task_id}")
            if check.json()["status"] in ("done", "failed"):
                break
            await asyncio.sleep(0.1)

        resp = await client.get(f"tasks/{task_id}/record")
        assert resp.status_code == 200
        assert resp.headers.get("content-type") == "application/zip"
        assert resp.content[:2] == b"PK"

    @pytest.mark.asyncio(loop_scope="function")
    async def test_record_export_is_told_the_network_hosts_of_libraries(
        self, client: AsyncClient, repo: Repository, stop_worker: None, monkeypatch: pytest.MonkeyPatch
    ):
        task = await repo.create_task(task_type=TaskType.SCRAPE, payload={"number": "SSIS-497"})
        monkeypatch.setattr(Repository, "get_task", AsyncMock(return_value=SimpleNamespace(status=TaskStatus.DONE)))
        share = SimpleNamespace(path=r"\\nasbox\films", extra_paths=["//other/x"], cloud_path=None)
        monkeypatch.setattr(Repository, "list_libraries", AsyncMock(return_value=[share]))
        build = Mock(return_value=b"PK")
        monkeypatch.setattr("amane.api.routes.tasks.build_record_zip", build)

        assert (await client.get(f"tasks/{task.id}/record")).status_code == 200
        assert build.call_args.kwargs["hosts"] == ["nasbox", "other"]

    @pytest.mark.asyncio(loop_scope="function")
    async def test_record_include_secrets_param_is_ignored(self, client: AsyncClient, safe_path: Path):
        """Q116: include_secrets 已移除; 传了照常 200, 导出包仍是脱敏记录, 不含 .secrets 文件."""
        scan_dir = safe_path / "record_videos2"
        scan_dir.mkdir()
        lib = (await client.post("libraries", json={"path": str(scan_dir)})).json()
        resp = await client.post("tasks", json={"type": "refresh", "library_id": lib["id"], "scan": ["add"]})
        task_id = resp.json()["id"]
        for _ in range(50):
            if (await client.get(f"tasks/{task_id}")).json()["status"] in ("done", "failed"):
                break
            await asyncio.sleep(0.1)

        resp = await client.get(f"tasks/{task_id}/record?include_secrets=true")
        assert resp.status_code == 200
        with zipfile.ZipFile(io.BytesIO(resp.content)) as zf:
            names = zf.namelist()
            assert not any(".secrets" in n for n in names)
            manifest = json.loads(zf.read(f"task-{task_id}/manifest.json"))
            assert manifest["redacted"] is True

    @requires_symlink
    @pytest.mark.asyncio(loop_scope="function")
    async def test_scope_path_lands_on_real_path(self, client: AsyncClient, repo: Repository, safe_path: Path):
        """范围路径与库路径同一形式: 文件选择器给的是真实路径, 别名写法必须先解析为真实路径再入队."""
        real = safe_path / "movies"
        (real / "sub").mkdir(parents=True)
        alias = safe_path / "alias"
        alias.symlink_to(real, target_is_directory=True)
        lib = await repo.create_library(name="a", path=str(real))

        submitted = await client.post(
            "tasks", json={"type": "scan_invalid", "library_id": lib.id, "path": str(alias / "sub")}
        )

        assert submitted.status_code == 202
        assert submitted.json()["payload"]["path"] == str(real / "sub")


class TestTaskLog:
    """GET /tasks/{id}/log - 展开详情时按需读取 task.log 尾部"""

    @pytest.mark.asyncio(loop_scope="function")
    async def test_log_tail_and_missing(self, app: FastAPI, client: AsyncClient, repo: Repository, stop_worker: None):
        assert (await client.get("tasks/9999/log")).status_code == 404

        task = await repo.create_task(task_type=TaskType.CLEANUP, payload={})
        assert task.id is not None
        missing = await client.get(f"tasks/{task.id}/log")
        assert missing.status_code == 200
        assert missing.json() == {"entries": [], "truncated": False}

        root = task_dir_for(app.state.runtime.config.cold.log_dir, task.id)
        root.mkdir(parents=True)
        lines = [
            {"event": "first", "task_id": task.id, "logger": "amane.scheduler.worker", "level": "info"},
            "not json",
            {"event": "second", "logger": "amane.handlers.file", "level": "warning", "files_removed": 2},
            {"event": "third", "logger": "amane.scheduler.worker", "level": "info"},
        ]
        (root / "task.log").write_text("\n".join(line if isinstance(line, str) else json.dumps(line) for line in lines))

        page = await client.get(f"tasks/{task.id}/log", params={"limit": 2})
        assert page.status_code == 200
        body = page.json()
        assert body["truncated"] is True
        assert [entry["message"] for entry in body["entries"]] == ["second", "third"]
        assert body["entries"][0]["level"] == "WARNING"
        assert body["entries"][0]["source"] == "file"
        assert body["entries"][0]["context"] == {"files_removed": 2}

        full = (await client.get(f"tasks/{task.id}/log")).json()
        assert full["truncated"] is False
        assert [entry["message"] for entry in full["entries"]] == ["first", "second", "third"]
        assert full["entries"][0]["context"] == {"task_id": task.id}

        assert (await client.get(f"tasks/{task.id}/log", params={"limit": 0})).status_code == 422
        assert (await client.get(f"tasks/{task.id}/log", params={"limit": 5001})).status_code == 422


class TestRetranslate:
    @pytest.mark.asyncio(loop_scope="function")
    async def test_selects_kana_plots_only_and_dry_run_creates_nothing(
        self, client: AsyncClient, repo: Repository, stop_worker: None
    ):
        lib = await repo.create_library(name="t", path="/lib-rt")
        assert lib.id is not None
        lib_id = lib.id
        kana = "これは翻訳されなかった日本語のあらすじです。"
        zh = "这是已经翻译好的中文简介, 只夹一个ア字."
        for number, plot, name in (("RT-1", kana, "a"), ("RT-2", zh, "b"), ("RT-3", None, "c")):
            await repo.upsert_metadata(number=number, plot=plot)
            meta = await repo.get_metadata_by_number(number)
            assert meta is not None
            await repo.create_media_file(lib_id, path=f"/lib-rt/{name}.mp4", metadata_id=meta.id)

        dry = await client.post("tasks/retranslate", json={"dry_run": True})
        assert dry.status_code == 200
        assert dry.json()["matched"] == 1
        assert dry.json()["numbers"] == ["RT-1"]
        assert dry.json()["submitted"] == 0
        assert await repo.count_tasks() == 0

        other = await client.post("tasks/retranslate", json={"library_id": lib_id + 99})
        assert other.json()["matched"] == 0

        real = await client.post("tasks/retranslate", json={"confirm_all": True})
        assert real.json()["submitted"] == 1
        [task] = await repo.list_tasks()
        assert task.payload["number"] == "RT-1"
        assert not task.payload.get("legacy_nfo")  # 只重译, 用不着读旧 NFO
        assert sorted(task.payload["use_cache"]) == ["metadata", "trans"]

        # 再提交一次: 覆盖既有排队任务, 沿用其 legacy_nfo.
        again = await client.post("tasks/retranslate", json={"confirm_all": True})
        assert again.json()["overwritten"] == 1

    @pytest.mark.asyncio(loop_scope="function")
    async def test_metadata_ids_scope_the_run_and_need_no_confirm_all(
        self, client: AsyncClient, repo: Repository, stop_worker: None
    ):
        """片库里选中 / 筛出的影片补译 (台账 Q211): 只处理给定影片, 不算全库, 真跑不必 confirm_all."""
        lib = await repo.create_library(name="t2", path="/lib-rt2")
        assert lib.id is not None
        kana = "これは翻訳されなかった日本語のあらすじです。"
        ids: dict[str, int] = {}
        for number in ("RS-1", "RS-2", "RS-3"):
            await repo.upsert_metadata(number=number, plot=kana)
            meta = await repo.get_metadata_by_number(number)
            assert meta is not None and meta.id is not None
            ids[number] = meta.id
            await repo.create_media_file(lib.id, path=f"/lib-rt2/{number}.mp4", metadata_id=meta.id)

        dry = await client.post("tasks/retranslate", json={"dry_run": True, "metadata_ids": [ids["RS-1"], ids["RS-3"]]})
        assert dry.json()["numbers"] == ["RS-1", "RS-3"]
        assert await repo.count_tasks() == 0

        real = await client.post("tasks/retranslate", json={"metadata_ids": [ids["RS-2"]]})
        assert real.status_code == 200
        assert (real.json()["matched"], real.json()["submitted"]) == (1, 1)
        [task] = await repo.list_tasks()
        assert task.payload["number"] == "RS-2"

        empty = await client.post("tasks/retranslate", json={"metadata_ids": []})
        assert empty.status_code == 200
        assert empty.json()["matched"] == 0


@pytest.mark.asyncio(loop_scope="function")
async def test_filter_batch_leaves_tasks_that_arrived_after_listing(
    client: AsyncClient, repo: Repository, stop_worker: None
) -> None:
    """(fork) 按筛选批量只动看到的那一批; 不带 seen_ids 不执行."""
    first = await repo.create_task(TaskType.SCRAPE, {"number": "SEE-001"})
    assert first.id is not None
    seen = await _listed(client, "cancel", "queued")
    later = await repo.create_task(TaskType.SCRAPE, {"number": "SEE-002"})
    assert later.id is not None
    body = {"action": "cancel", "status": ["queued"]}
    assert (await client.post("tasks/batch", json=body)).status_code == 422
    assert (await client.post("tasks/batch", json=body | {"seen_ids": seen})).json()["affected"] == 1
    task = await repo.get_task(later.id)
    assert task is not None and task.status is TaskStatus.QUEUED


@pytest.mark.asyncio(loop_scope="function")
async def test_record_zip_is_built_off_the_event_loop(
    client: AsyncClient, repo: Repository, stop_worker: None, monkeypatch: pytest.MonkeyPatch
):
    threads: list[threading.Thread] = []

    def build(*_: object, **__: object) -> bytes:
        threads.append(threading.current_thread())
        return b"zip"

    monkeypatch.setattr(tasks_route, "build_record_zip", build)
    task = await repo.create_task(task_type=TaskType.SCRAPE, payload={"number": "SSIS-497"})
    assert task.id is not None
    await finish_task(repo, task.id)
    assert (await client.get(f"tasks/{task.id}/record")).status_code == 200
    assert threads and threads[0] is not threading.current_thread()


@pytest.mark.asyncio(loop_scope="function")
async def test_pause_by_script_is_recorded_as_system(client: AsyncClient):
    """(fork) 没写 ``by`` 时按请求来源认: 带操作者名的脚本记 system."""
    paused = await client.post("tasks/worker/pause", headers={"X-Amane-Operator": "sync-script"})
    assert paused.json()["paused_by"] == "system"
    await client.post("tasks/worker/resume")  # 暂停中再按保留最早那次的人
    assert (await client.post("tasks/worker/pause")).json()["paused_by"] == "user"
    await client.post("tasks/worker/resume")
