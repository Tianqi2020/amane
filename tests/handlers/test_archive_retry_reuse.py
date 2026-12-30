"""(fork) 旧值归档写不进后重来: 刚取到的快照直接用, 不重新联网."""

from pathlib import Path

import pytest

from amane.crawlers.models import MediaMetadata
from amane.db import raw_archive
from amane.db.repository import Repository
from amane.enums import TaskType
from amane.handlers import ScrapeHandler, ScrapePayload
from amane.handlers import scrape as scrape_mod
from amane.media import ResourceStore
from amane.observability.recorder import _task_id_ctx
from amane.parsing import ContentType
from tests.handlers.test_online_check import _attach_file, _Crawler, _Factory, _hot


@pytest.mark.asyncio(loop_scope="function")
async def test_retry_after_archive_failure_does_not_refetch(
    repo: Repository, resource_store: ResourceStore, tmp_path: Path
) -> None:
    base = {"number": "ABC-123", "title": "朝の散歩と夏の約束", "release": "2018-08-19", "runtime": 148}
    meta = await repo.upsert_metadata(
        number="ABC-123", title=base["title"], release="2018-08-19", raw={"dmm": MediaMetadata(**base).model_dump()}
    )
    await _attach_file(repo, meta)
    calls: list[str] = []

    class Counting(_Crawler):
        async def fetch(self, query, options=None):
            calls.append("dmm")
            return await super().fetch(query, options)

    fresh = MediaMetadata.model_validate({**base, "title": "新しい題名", "actors": ["試験花子"]})
    handler = ScrapeHandler(
        repo=repo,
        factory=_Factory({"dmm": Counting(fresh), "javdb": _Crawler(None), "avbase": _Crawler(None)}),
        resource_store=resource_store,
        pipeline_config=_hot(),
    )
    payload = ScrapePayload(
        number="ABC-123", content_type=ContentType.CENSORED, use_cache=set()
    )  # 真去取, 才有旧值要归档
    token = _task_id_ctx.set(987)
    blocker = tmp_path / "file"
    blocker.write_bytes(b"")
    raw_archive.set_archive_dir(blocker / "archive")
    try:
        with pytest.raises(raw_archive.ArchiveWriteError):
            await handler.handle(payload)
        assert calls == ["dmm"]
        raw_archive.set_archive_dir(tmp_path / "ok")
        result = await handler.handle(payload)
        assert result.success is True and calls == ["dmm"]
    finally:
        raw_archive.set_archive_dir(None)
        _task_id_ctx.reset(token)


@pytest.mark.asyncio(loop_scope="function")
async def test_snapshots_of_abandoned_tasks_are_dropped(
    repo: Repository, resource_store: ResourceStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    """重试用尽、排队时取消、手动重试换了任务 id: 留着等重来的快照不再有人用, 下一次刮削清掉."""
    waiting = await repo.create_task(TaskType.SCRAPE, {"number": "ABC-001"})
    failed = await repo.create_task(TaskType.SCRAPE, {"number": "ABC-002"})
    assert waiting.id is not None and failed.id is not None
    await repo.fail_task(failed.id, error="x")
    held: dict[int, dict] = {waiting.id: {}, failed.id: {}, 999_999: {}}
    monkeypatch.setattr(scrape_mod, "_FETCHED", held)
    handler = ScrapeHandler(repo=repo, factory=_Factory({}), resource_store=resource_store, pipeline_config=_hot())

    await handler._drop_abandoned_fetched(0)

    assert list(held) == [waiting.id]
