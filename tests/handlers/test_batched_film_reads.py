"""(fork, Q455) 整库扫描的读库批量做: SQL 条数不随影片数线性增长, 结果与逐条读一致."""

from __future__ import annotations

from typing import TYPE_CHECKING

import pytest
from sqlalchemy import event
from sqlalchemy.engine import Engine

from amane.config import HotSettings
from amane.enums import Language
from amane.handlers import rescue_failures, source_gaps, translation_rejudge
from amane.lineage.store import LINEAGE_DB_NAME, LineageStore
from amane.release_version.service import load_file_facts, load_file_facts_many

from .test_duration_review_groups import _add, _lib

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable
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
async def test_rescue_resolution_does_not_query_film_by_film(repo: Repository, monkeypatch: pytest.MonkeyPatch) -> None:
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
    counts = []
    for total in (10, 60):
        for i in range(total):
            await repo.upsert_metadata(number=f"259LUXU-{i:03}")
        metas = await repo.get_metadata_by_ids(sorted(await repo.live_metadata_ids()))
        counts.append(await _statements(lambda m=metas: source_gaps.load_facts(repo, HotSettings(), None, m, {})))
    assert counts[1] - counts[0] <= 10, f"statements for 10 / 60 films: {counts}"


@pytest.mark.asyncio
async def test_batched_file_facts_match_the_single_read(repo: Repository, tmp_path: Path) -> None:
    """多段、中字与普通副本并存、分集号重复 (认不出时长)、读不到时长、没有文件: 批量与逐条一致."""
    lib = await _lib(repo, tmp_path)
    ids = []
    for number, files in (
        ("BBB-001", [("BBB-001-cd1.mp4", 60), ("BBB-001-cd2.mp4", 60), ("BBB-001-C-cd1.mp4", 30)]),
        ("BBB-002", [("BBB-002-cd1.mp4", 10), ("BBB-002-cd1.mkv", 10)]),
        ("BBB-003", [("BBB-003.mp4", None), ("BBB-003-C.mp4", 90)]),
        ("BBB-004", []),
    ):
        meta = await repo.upsert_metadata(number=number)
        assert meta.id is not None
        ids.append(meta.id)
        for name, minutes in files:
            await _add(repo, lib, tmp_path / name, minutes, meta.id)
    many = await load_file_facts_many(repo, ids)
    assert set(many) == set(ids[:3])
    for metadata_id in ids[:3]:
        assert many[metadata_id] == await load_file_facts(repo, metadata_id)
