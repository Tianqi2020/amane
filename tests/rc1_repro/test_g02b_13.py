"""G02b-13: 批量处理的 SQL 条数不应随影片数线性增长 (逐条查库).

取三处代表 (兜底失败行结案、译文重判挑片、缺项判定取材料), 用临时库分别放 10 部和 60 部, 比两次的 SQL 条数.
只核对「是不是逐条查」, 不判断在现有片库大小上是不是瓶颈."""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from typing import TYPE_CHECKING

import pytest
from sqlalchemy import event
from sqlalchemy.engine import Engine

from amane.config import HotSettings
from amane.enums import Language
from amane.handlers import rescue_failures, source_gaps, translation_rejudge
from amane.lineage.store import LINEAGE_DB_NAME, LineageStore

if TYPE_CHECKING:
    from pathlib import Path

    from amane.db.repository import Repository


async def _statements(run: Callable[[], Awaitable[object]]) -> int:
    seen: list[str] = []

    def note(*args: object) -> None:
        seen.append(str(args[2]))

    event.listen(Engine, "before_cursor_execute", note)
    try:
        await run()
    finally:
        event.remove(Engine, "before_cursor_execute", note)
    return len(seen)


async def _films(repo: Repository, first: int, last: int) -> None:
    for i in range(first, last):
        await repo.upsert_metadata(number=f"AAA-{i:03}", plot="简介。")


@pytest.mark.asyncio
async def test_translation_rejudge_does_not_query_film_by_film(repo: Repository, tmp_path: Path) -> None:
    counts = []
    for round_, (first, last) in enumerate(((0, 10), (10, 60))):
        await _films(repo, first, last)
        store = LineageStore(tmp_path / f"{round_}-{LINEAGE_DB_NAME}")
        try:
            counts.append(
                await _statements(lambda s=store: translation_rejudge._queue_films(repo, s, Language.ZH_CN, set()))
            )
        finally:
            await store.close()
    assert counts[1] - counts[0] <= 10, f"statements for 10 / 60 films: {counts}"


@pytest.mark.asyncio
async def test_rescue_resolution_does_not_query_film_by_film(
    repo: Repository, monkeypatch: pytest.MonkeyPatch
) -> None:
    class Row:
        def __init__(self, metadata_id: int) -> None:
            self.id, self.metadata_id, self.wanted, self.costar_only = metadata_id, metadata_id, ["plot"], False

    counts = []
    for total in (10, 60):
        await _films(repo, 0, total)
        ids = sorted(await repo.live_metadata_ids())

        async def rows(*_: object, _ids: list[int] = ids, **__: object) -> list[Row]:
            return [Row(i) for i in _ids]

        monkeypatch.setattr(repo, "unresolved_rescue_failures", rows)
        counts.append(await _statements(lambda: rescue_failures.resolve_filled_elsewhere(repo, HotSettings())))
    assert counts[1] - counts[0] <= 10, f"statements for 10 / 60 films: {counts}"


@pytest.mark.asyncio
async def test_source_gap_facts_do_not_query_film_by_film(repo: Repository) -> None:
    """前提: MGS 系番号 (带三位数字前缀) 的片, ``_mgs_archive_wanted`` 会逐部读绑定文件."""
    counts = []
    for total in (10, 60):
        for i in range(total):
            await repo.upsert_metadata(number=f"259LUXU-{i:03}")
        metas = [await repo.get_metadata(i) for i in sorted(await repo.live_metadata_ids())]
        counts.append(
            await _statements(
                lambda m=metas: source_gaps.load_facts(repo, HotSettings(), None, m, {})  # type: ignore[arg-type]
            )
        )
    assert counts[1] - counts[0] <= 10, f"statements for 10 / 60 films: {counts}"
