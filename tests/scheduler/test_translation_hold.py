"""(fork) 简介译文连续不合格时, 队尾的重译任务等 30 到 300 秒再出队; 别的任务照常."""

import asyncio

import pytest

from amane.db.models import MediaFileStatus, TaskGroupKind, TaskStatus, TaskType
from amane.db.repository import Repository
from amane.handlers import ScrapePayload
from amane.handlers.models import ScrapePart
from amane.handlers.protocol import TaskHandler, TaskResult
from amane.llm.availability import Pause, translation_gate
from amane.scheduler.translation_hold import STREAK, TranslationHold
from amane.scheduler.worker import AsyncWorker
from tests.scheduler.test_worker import recv, stop_worker

BAD, OK = {"plot_outcome": "names_altered"}, {"plot_outcome": "ok"}


def _retry(number: str, media_file_id: int | None = None) -> dict[str, object]:
    return ScrapePayload(
        number=number,
        media_file_id=media_file_id,
        parts={ScrapePart.translation},
        no_organize=True,
        translation_retry=1,
    ).model_dump(mode="json")


class TestHoldSeconds:
    @pytest.mark.parametrize(
        ("results", "seconds"),
        [
            ([BAD] * (STREAK - 1), 0),
            ([BAD] * STREAK, 30),
            ([BAD] * (STREAK + 1), 60),
            ([BAD] * (STREAK + 3), 240),
            ([BAD] * (STREAK + 4), 300),
            ([BAD] * 200, 300),
            ([*[BAD] * (STREAK - 1), OK, *[BAD] * (STREAK - 1)], 0),
            ([*[BAD] * STREAK, OK], 0),
            ([BAD, {}, None, {"plot_outcome": None}, BAD], 30),  # 没问过模型的不影响记数
        ],
    )
    def test_streak(self, results: list[dict[str, str] | None], seconds: int) -> None:
        now = [1000.0]
        hold = TranslationHold(clock=lambda: now[0])
        for result in results:
            hold.note(result)
        assert hold.active() is (seconds > 0)
        now[0] += seconds - 0.5
        assert hold.active() is (seconds > 0)
        now[0] += 0.5
        assert hold.active() is False

    def test_held_while_the_translation_backend_is_paused(self) -> None:
        gate, hold = translation_gate(), TranslationHold(clock=lambda: 0.0)
        gate.supervised = True
        try:
            gate.set(Pause.SERVICE_DOWN)
            assert hold.active() is True
            gate.clear()
            assert hold.active() is False
        finally:
            gate.supervised = False
            gate.clear()


@pytest.mark.asyncio(loop_scope="function")
class TestQueue:
    async def test_claim_skips_only_retry_tasks(self, repo: Repository) -> None:
        retry = await repo.create_task(TaskType.SCRAPE, _retry("AAA-001"), priority=5)
        plain = await repo.create_task(TaskType.SCRAPE, {"number": "AAA-002"})
        claimed = await repo.claim_next_task(skip_translation_retries=True)
        assert claimed is not None and claimed.id == plain.id
        assert await repo.claim_next_task(skip_translation_retries=True) is None
        claimed = await repo.claim_next_task()
        assert claimed is not None and claimed.id == retry.id

    async def test_worker_holds_retries_after_consecutive_failures(self, repo: Repository) -> None:
        class _Bad(TaskHandler):
            payload_type = dict

            def __init__(self) -> None:
                self.calls: list[str] = []

            async def handle(self, payload: dict) -> TaskResult:
                self.calls.append(str(payload["number"]))
                return TaskResult(success=True, result=dict(BAD))

        handler = _Bad()
        worker = AsyncWorker(repo=repo, handlers={TaskType.SCRAPE: handler}, poll_interval=0.05, concurrency=1)
        for index in range(STREAK):
            await repo.create_task(TaskType.SCRAPE, {"number": f"BBB-00{index}"})
        retry = await repo.create_task(TaskType.SCRAPE, _retry("BBB-100"), priority=-2)
        worker.start()
        try:
            await recv(worker, STREAK)
            await asyncio.sleep(0.2)
            assert "BBB-100" not in handler.calls
            await repo.create_task(TaskType.SCRAPE, {"number": "BBB-200"})  # 别的任务不受影响
            await recv(worker, 1)
            assert handler.calls[-1] == "BBB-200"
            row = await repo.get_task(retry.id or 0)
            assert row is not None and row.status is TaskStatus.QUEUED
        finally:
            await stop_worker(worker)

    async def test_retries_count_towards_the_automatic_retranslation_limit(self, repo: Repository) -> None:
        """队尾重译过的影片, 空闲时的自动重译把这些次数算进去; 离线重算排的不带文件, 按结果里的影片找文件."""
        library = await repo.create_library(name="l", path="/media/l")
        meta = await repo.upsert_metadata(number="CCC-001", plot="あらすじ")
        assert library.id is not None
        file = await repo.create_media_file(
            library.id,
            path="/media/l/CCC-001.mp4",
            number="CCC-001",
            status=MediaFileStatus.SCRAPED,
            metadata_id=meta.id,
        )
        assert file.id is not None and meta.id is not None
        group = await repo.create_task_group(TaskGroupKind.RETRANSLATE, "", {"auto": True})
        await repo.create_task(TaskType.SCRAPE, _retry("CCC-001", file.id), group_id=group.id)  # 组里的不重复计
        unbound = await repo.create_task(TaskType.SCRAPE, _retry("CCC-001"))
        await repo.create_task(TaskType.SCRAPE, {"number": "CCC-001", "media_file_id": file.id})  # 普通刮削不算
        assert (await repo.auto_retranslate_history())[file.id][0] == 1
        while (task := await repo.claim_next_task()) is not None:
            await repo.complete_task(task.id or 0, {"metadata_id": meta.id} if task.id == unbound.id else {})
        assert (await repo.auto_retranslate_history())[file.id][0] == 2


@pytest.mark.asyncio(loop_scope="function")
async def test_manual_retranslate_waits_while_the_model_service_is_down(repo: Repository) -> None:
    """(fork) 横幅说任务停在队列里: 手动重译 (只重做翻译) 在服务没起时不认领, 恢复后接着做."""

    class _Ok(TaskHandler):
        payload_type = dict

        def __init__(self) -> None:
            self.calls: list[str] = []

        async def handle(self, payload: dict) -> TaskResult:
            self.calls.append(str(payload["number"]))
            return TaskResult(success=True, result=dict(OK))

    manual = ScrapePayload(number="AAA-001", parts={ScrapePart.translation}, no_organize=True)
    row = await repo.create_task(TaskType.SCRAPE, manual.model_dump(mode="json"), priority=5)
    await repo.create_task(TaskType.SCRAPE, {"number": "AAA-002"})
    handler = _Ok()
    worker = AsyncWorker(repo=repo, handlers={TaskType.SCRAPE: handler}, poll_interval=0.05, concurrency=1)
    gate = translation_gate()
    gate.supervised = True
    gate.set(Pause.SERVICE_DOWN)
    try:
        worker.start()
        await recv(worker, 1)
        await asyncio.sleep(0.2)
        assert handler.calls == ["AAA-002"]
        held = await repo.get_task(row.id or 0)
        assert held is not None and held.status is TaskStatus.QUEUED
        gate.clear()
        await recv(worker, 1)
        assert handler.calls == ["AAA-002", "AAA-001"]
    finally:
        gate.supervised = False
        gate.clear()
        await stop_worker(worker)
