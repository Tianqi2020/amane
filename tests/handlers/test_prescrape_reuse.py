"""(fork) 预先刮削 (``downloads/prescrape.py``) 的资料在片子入库后被复用: 不新建第二条条目."""

from __future__ import annotations

from typing import TYPE_CHECKING

import pytest

from amane.db.models import TaskType
from amane.downloads.prescrape import queue_prescrape
from amane.handlers import ScrapePayload
from tests.handlers.test_scrape_siblings import NUMBER, FilmSite, _handler, _video

if TYPE_CHECKING:
    from pathlib import Path

    from amane.db.repository import Repository
    from amane.media import ResourceStore


@pytest.mark.asyncio(loop_scope="function")
async def test_prescraped_entry_is_reused_when_the_video_arrives(
    repo: Repository, resource_store: ResourceStore, tmp_path: Path
) -> None:
    site = FilmSite(2015, "预先刮到的片")
    handler = _handler(repo, resource_store, site)
    assert await queue_prescrape(repo, [NUMBER]) == 1
    [task] = await repo.list_tasks(task_types=(TaskType.SCRAPE,), limit=10)
    queued = ScrapePayload.model_validate(task.payload)
    assert queued.no_organize and queued.media_file_id is None

    assert (await handler.handle(queued)).success
    [prescraped] = await repo.list_metadata_by_number(NUMBER)
    assert prescraped.id is not None

    media_id = await _video(repo, tmp_path, "arrived", None)
    arrived = await handler.handle(
        ScrapePayload(number=NUMBER, content_type=queued.content_type, media_file_id=media_id)
    )

    assert arrived.success
    [after] = await repo.list_metadata_by_number(NUMBER)  # 还是一条
    media = await repo.get_media_file(media_id=media_id)
    assert media is not None and media.metadata_id == after.id == prescraped.id
    assert (after.title, after.release) == (prescraped.title, prescraped.release) == ("预先刮到的片", "2015-05-05")
    assert await queue_prescrape(repo, [NUMBER]) == 0
