"""(fork) 落盘前推演不卡住事件循环; 让出给别的任务."""

import asyncio
from typing import TYPE_CHECKING

import pytest

from amane.handlers import organize_preflight as module

if TYPE_CHECKING:
    from amane.db.repository import Repository


@pytest.mark.asyncio
async def test_preflight_lets_other_work_run(repo: Repository, monkeypatch: pytest.MonkeyPatch) -> None:
    from amane.config import HotSettings

    library = await repo.create_library(name="lib", path="/lib")
    assert library.id is not None
    for i in range(20):
        meta = await repo.upsert_metadata(f"AAA-{i:03}", title="t")
        await repo.create_media_file(library_id=library.id, path=f"/lib/{i}.mp4", metadata_id=meta.id)
    monkeypatch.setattr(module, "YIELD_EVERY", 1, raising=False)
    ticks = [0]
    seen: list[int] = []
    real = module.mismatched_folder

    def spy(*args: object) -> object:
        seen.append(ticks[0])
        return real(*args)  # type: ignore[arg-type]

    monkeypatch.setattr(module, "mismatched_folder", spy)

    async def tick() -> None:
        while True:
            ticks[0] += 1
            await asyncio.sleep(0)

    other = asyncio.create_task(tick())
    hot = HotSettings()
    hot.nfo.duplicate_check = False
    hot.nfo.series_folder_check = True
    try:
        await module.organize_preflight(repo, hot)
    finally:
        other.cancel()
    assert len(seen) >= 20 and len(set(seen)) >= 20  # 每部之间别的任务都跑得到
