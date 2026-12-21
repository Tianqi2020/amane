"""/tasks/batch/submit HTTP 接线: 逐项解析、计数口径与整批入队."""

from typing import TYPE_CHECKING

import pytest
import structlog.testing

from amane.db.models import FacetKind, TaskType

if TYPE_CHECKING:
    from pathlib import Path

    from httpx2 import AsyncClient

    from amane.db.repository import Repository


class TestTaskBatchSubmit:
    @pytest.mark.asyncio(loop_scope="function")
    async def test_scrape_by_media_id_and_number(
        self, client: AsyncClient, seed_library: Repository, stop_worker: None
    ) -> None:
        """media_id 按挂载路径推断并保留文件 id; number 直接入队并透传给定字段."""
        media = await seed_library.create_media_file(library_id=1, path="/video/ABC-123-C.mp4")
        assert media.id is not None

        resp = await client.post(
            "tasks/batch/submit",
            json={
                "submissions": [
                    {"type": "scrape", "media_id": media.id},
                    {"type": "scrape", "number": "DEF-456", "content_type": "uncensored", "use_cache": []},
                ]
            },
        )
        assert resp.status_code == 202
        body = resp.json()
        assert (body["submitted"], body["missing"], body["skipped"]) == (2, 0, 0)

        from_media = await seed_library.get_task(body["task_ids"][0])
        from_number = await seed_library.get_task(body["task_ids"][1])
        assert from_media is not None and from_number is not None
        assert from_media.type == TaskType.SCRAPE
        assert from_media.payload["number"] == "ABC-123"
        assert from_media.payload["media_file_id"] == media.id
        assert from_media.payload["content_type"] == "censored"
        assert from_number.payload["number"] == "DEF-456"
        assert from_number.payload["content_type"] == "uncensored"
        assert from_number.payload["use_cache"] == []

    @pytest.mark.asyncio(loop_scope="function")
    async def test_scrape_no_organize_and_variant_reach_the_payload(
        self, client: AsyncClient, seed_library: Repository, stop_worker: None
    ) -> None:
        """(fork) 「重试翻译」这类按文件重提的刮削带 no_organize / variant 入队; 缺省时不出现在载荷里."""
        media = await seed_library.create_media_file(library_id=1, path="/video/NOO-123-C.mp4")
        assert media.id is not None
        resp = await client.post(
            "tasks/batch/submit",
            json={
                "submissions": [
                    {"type": "scrape", "media_id": media.id, "no_organize": True, "variant": "v1"},
                    {"type": "scrape", "number": "NOO-999"},
                ]
            },
        )
        assert resp.status_code == 202
        ids = resp.json()["task_ids"]
        flagged = await seed_library.get_task(ids[0])
        plain = await seed_library.get_task(ids[1])
        assert flagged is not None and plain is not None
        assert flagged.payload["no_organize"] is True and flagged.payload["variant"] == "v1"
        assert "no_organize" not in plain.payload and "variant" not in plain.payload

    @pytest.mark.asyncio(loop_scope="function")
    async def test_missing_and_in_request_duplicates(
        self, client: AsyncClient, seed_library: Repository, stop_worker: None
    ) -> None:
        """同番号无文件去重; 有文件时按文件各建一条 (逐文件结算不能合并)."""
        first = await seed_library.create_media_file(library_id=1, path="/video/GHI-789-C.mp4")
        second = await seed_library.create_media_file(library_id=1, path="/video/backup/GHI-789-C.mp4")
        assert first.id is not None and second.id is not None

        resp = await client.post(
            "tasks/batch/submit",
            json={
                "submissions": [
                    {"type": "scrape", "number": "dup-1"},
                    {"type": "scrape", "number": "DUP-1"},
                    {"type": "scrape", "media_id": first.id, "number": "SAME-1"},
                    {"type": "scrape", "media_id": second.id, "number": "SAME-1"},
                    {"type": "scrape", "media_id": 999_999},
                    {"type": "actor_scrape", "actor_id": 999_999},
                ]
            },
        )
        assert resp.status_code == 202
        body = resp.json()
        assert (body["submitted"], body["missing"], body["skipped"]) == (3, 2, 1)
        assert len(body["task_ids"]) == 3

    @pytest.mark.asyncio(loop_scope="function")
    async def test_actor_scrape_reuses_active_task(
        self, client: AsyncClient, seed_library: Repository, stop_worker: None
    ) -> None:
        await seed_library.upsert_metadata(number="ACT-BATCH-SCRAPE", actors=["BatchScrape"])
        actors, _ = await seed_library.list_facets(FacetKind.ACTOR)
        actor_id = next(a.id for a in actors if a.name == "BatchScrape")
        assert actor_id is not None
        existing = await seed_library.create_task(task_type=TaskType.ACTOR_SCRAPE, payload={"actor_id": actor_id})
        assert existing.id is not None

        resp = await client.post(
            "tasks/batch/submit",
            json={
                "submissions": [
                    {"type": "actor_scrape", "actor_id": actor_id},
                    {"type": "actor_scrape", "actor_id": actor_id},
                ]
            },
        )
        assert resp.status_code == 202
        body = resp.json()
        assert (body["submitted"], body["skipped"]) == (1, 1)
        assert body["task_ids"] == [existing.id]

    @pytest.mark.asyncio(loop_scope="function")
    async def test_other_types_resolve_per_item(
        self, client: AsyncClient, seed_library: Repository, stop_worker: None, safe_path: Path
    ) -> None:
        """非刮削类型逐条走单条解析: 库默认值照常落到 payload, 库缺失计入 missing."""
        lib = await seed_library.create_library(name="batch", path=str(safe_path))
        resp = await client.post(
            "tasks/batch/submit",
            json={
                "submissions": [
                    {"type": "refresh", "library_id": lib.id},
                    {"type": "refresh", "library_id": 999_999},
                ]
            },
        )
        assert resp.status_code == 202
        body = resp.json()
        assert (body["submitted"], body["missing"]) == (1, 1)
        task = await seed_library.get_task(body["task_ids"][0])
        assert task is not None
        assert task.type == TaskType.REFRESH
        assert task.payload["path"] == str(safe_path)

    @pytest.mark.asyncio(loop_scope="function")
    async def test_parameter_error_aborts_whole_batch(
        self, client: AsyncClient, seed_library: Repository, stop_worker: None, safe_path: Path
    ) -> None:
        """参数互斥属请求级错误: 整批不入队, 不降级为 missing."""
        lib = await seed_library.create_library(name="batch", path=str(safe_path))
        resp = await client.post(
            "tasks/batch/submit",
            json={
                "submissions": [
                    {"type": "scrape", "number": "OK-1"},
                    {"type": "organize", "library_id": lib.id, "path": str(safe_path), "media_file_ids": [1]},
                ]
            },
        )
        assert resp.status_code == 422
        assert (await client.get("tasks")).json()["total"] == 0

    @pytest.mark.asyncio(loop_scope="function")
    async def test_rejects_invalid_bodies(self, client: AsyncClient) -> None:
        """空数组 / 未登记的 type / 缺来源 / 非法 use_cache / 超上限都是 422."""
        cases: list[list[dict[str, object]]] = [
            [],
            [{"type": "bogus"}],
            [{"type": "scrape"}],
            [{"type": "scrape", "number": "X", "use_cache": ["bogus"]}],
            [{"type": "cleanup"}] * 1001,
        ]
        for submissions in cases:
            resp = await client.post("tasks/batch/submit", json={"submissions": submissions})
            assert resp.status_code == 422, submissions


class TestQueuedScrapeDedupe:
    @pytest.mark.asyncio(loop_scope="function")
    async def test_resubmit_overwrites_queued_scrape(
        self, client: AsyncClient, seed_library: Repository, stop_worker: None
    ) -> None:
        """同一文件已有排队中的刮削: 不再新建, 新参数覆盖旧载荷, id 仍在 task_ids 并计入 overwritten; 已被认领的才另建."""
        media = await seed_library.create_media_file(library_id=1, path="/video/QDD-001.mp4")
        assert media.id is not None
        first = await client.post(
            "tasks/batch/submit", json={"submissions": [{"type": "scrape", "media_id": media.id}]}
        )
        assert first.json()["submitted"] == 1
        old_id = first.json()["task_ids"][0]

        again = await client.post(
            "tasks/batch/submit",
            json={"submissions": [{"type": "scrape", "media_id": media.id, "use_cache": [], "legacy_nfo": True}]},
        )
        body = again.json()
        assert (body["submitted"], body["overwritten"], body["skipped"]) == (1, 1, 0)
        assert body["task_ids"] == [old_id]
        queued = [t for t in await seed_library.list_tasks(task_types=[TaskType.SCRAPE]) if t.status.value == "queued"]
        assert [t.id for t in queued] == [old_id]
        assert queued[0].payload["use_cache"] == []
        assert queued[0].payload["legacy_nfo"] is True

        # 单条提交同样覆盖.
        single = await client.post("tasks", json={"type": "scrape", "media_id": media.id, "use_cache": ["trans"]})
        assert single.json()["id"] == old_id
        assert single.json()["payload"]["use_cache"] == ["trans"]

        # 旧任务已被认领 (RUNNING) 后再提交, 照常新建.
        claimed = await seed_library.claim_next_task()
        assert claimed is not None and claimed.id == old_id
        third = await client.post(
            "tasks/batch/submit", json={"submissions": [{"type": "scrape", "media_id": media.id}]}
        )
        assert (third.json()["submitted"], third.json()["overwritten"], third.json()["skipped"]) == (1, 0, 0)
        assert third.json()["task_ids"] != [old_id]


class TestPartialScrapeNeedsEntry:
    """只重做一部分 (parts 非空) 的刮削要有已刮过的条目可复用: 提交时就校验, 没有算 missing, 不建任务."""

    @pytest.mark.asyncio(loop_scope="function")
    async def test_batch_partial_without_entry_is_missing(
        self, client: AsyncClient, seed_library: Repository, stop_worker: None
    ) -> None:
        await seed_library.upsert_metadata(number="PRT-001")
        resp = await client.post(
            "tasks/batch/submit",
            json={
                "submissions": [
                    {"type": "scrape", "number": "prt-001", "parts": ["images"]},
                    {"type": "scrape", "number": "50297", "parts": ["images"]},
                    {"type": "scrape", "number": "PRT-404"},
                ]
            },
        )
        assert resp.status_code == 202
        body = resp.json()
        assert (body["submitted"], body["missing"]) == (2, 1)
        numbers = sorted(t.payload["number"] for t in await seed_library.list_tasks(task_types=[TaskType.SCRAPE]))
        assert numbers == ["PRT-404", "prt-001"]

    @pytest.mark.asyncio(loop_scope="function")
    async def test_batch_partial_by_media_id_without_entry_is_missing(
        self, client: AsyncClient, seed_library: Repository, stop_worker: None
    ) -> None:
        media = await seed_library.create_media_file(library_id=1, path="/video/PRM-123-C.mp4")
        assert media.id is not None
        resp = await client.post(
            "tasks/batch/submit",
            json={"submissions": [{"type": "scrape", "media_id": media.id, "parts": ["metadata"]}]},
        )
        body = resp.json()
        assert (body["submitted"], body["missing"]) == (0, 1)
        assert await seed_library.list_tasks(task_types=[TaskType.SCRAPE]) == []

    @pytest.mark.asyncio(loop_scope="function")
    async def test_single_partial_without_entry_is_404(
        self, client: AsyncClient, seed_library: Repository, stop_worker: None
    ) -> None:
        resp = await client.post("tasks", json={"type": "scrape", "number": "NOP-001", "parts": ["images"]})
        assert resp.status_code == 404
        assert await seed_library.list_tasks(task_types=[TaskType.SCRAPE]) == []
        await seed_library.upsert_metadata(number="NOP-001")
        ok = await client.post("tasks", json={"type": "scrape", "number": "NOP-001", "parts": ["images"]})
        assert ok.status_code == 202
        whole = await client.post("tasks", json={"type": "scrape", "number": "NOP-002"})
        assert whole.status_code == 202

    @pytest.mark.asyncio(loop_scope="function")
    async def test_skipped_partials_are_logged_with_samples(
        self, client: AsyncClient, seed_library: Repository, stop_worker: None
    ) -> None:
        subs = [{"type": "scrape", "number": f"LOG-{i:03d}", "parts": ["images"]} for i in range(7)]
        with structlog.testing.capture_logs() as logs:
            batch = await client.post("tasks/batch/submit", json={"submissions": subs})
            single = await client.post("tasks", json=subs[0])
        assert batch.json()["missing"] == 7 and single.status_code == 404
        events = [e for e in logs if e["event"] == "partial scrape skipped: no entry"]
        by_source = {e["source"]: e for e in events}
        assert by_source["tasks_batch_submit"]["count"] == 7
        assert by_source["tasks_batch_submit"]["samples"] == [f"LOG-{i:03d}" for i in range(5)]
        assert by_source["tasks_submit"]["count"] == 1
        assert all(e["log_level"] == "info" for e in events)
