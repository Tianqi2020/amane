"""(Q499) 没归属的影片当前快照按番号补归属: 只填番号对应唯一条目的行, 补完各片读到的快照不变."""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING

import pytest

from amane.aggregate.models import SiteObservation
from amane.lineage import append_only as ao
from amane.lineage.store import LineageStore
from amane.sources import SOURCES_DB_NAME, SourcesStore
from amane.sources.owner_fill import REPAIR_NAME, fill_snapshot_owners, fill_unowned_owners

if TYPE_CHECKING:
    from amane.db.repository import Repository

NOW = datetime(2026, 12, 12, 1, 0, tzinfo=UTC)


async def _write(store: SourcesStore, number: str, title: str, site: str = "dmm", **kw) -> None:
    obs = SiteObservation(
        key=site,
        payload={"number": number, "title": title},
        detail_url=f"https://x.test/{number}",
        fetched_at=NOW,
        pages=[],
    )
    await store.record_observations(subject_kind="movie", subject_key=number, observations=[obs], **kw)


async def _owners(store: SourcesStore) -> list[tuple[str, str, int | None, bool]]:
    rows = await ao.history_rows(await store.connection(), "snapshots")
    return [(r["subject_key"], r["site_key"], r["metadata_id"], r["superseded_by"] is None) for r in rows]


@pytest.mark.asyncio
async def test_fills_only_rows_whose_film_is_certain_and_reads_stay_the_same(tmp_path: Path) -> None:
    store = SourcesStore(tmp_path / SOURCES_DB_NAME)
    await _write(store, "AAA-001", "旧")
    await _write(store, "AAA-001", "新")  # 被取代的旧行不动
    await _write(store, "AAA-001", "另一站", site="javbus")
    await _write(store, "BBB-002", "同号两部")
    await _write(store, "CCC-003", "没有条目")
    await _write(store, "ddd-004", "写法不同")
    await _write(store, "EEE-005", "已有自己的行", metadata_id=5)
    await _write(store, "EEE-005", "又来一条没归属的")
    films = [(1, "AAA-001"), (2, "BBB-002"), (3, "BBB-002"), (4, "DDD-004"), (5, "EEE-005")]

    async def reads() -> list[dict]:
        return [await store.current_movie_raw(film_id, number, by_number=True) for film_id, number in films]

    before = await reads()
    out = await fill_unowned_owners(store, films)
    assert await reads() == before
    assert sorted(out.sites.items()) == [("dmm", 1), ("javbus", 1)]
    assert {reason: dict(numbers) for reason, numbers in out.skipped.items()} == {
        "siblings": {"BBB-002": 1},
        "no_film": {"CCC-003": 1},
        "spelling": {"ddd-004": 1},
        "has_own": {"EEE-005": 1},
    }
    assert await _owners(store) == [
        ("AAA-001", "dmm", None, False),
        ("AAA-001", "dmm", 1, True),
        ("AAA-001", "javbus", 1, True),
        ("BBB-002", "dmm", None, True),
        ("CCC-003", "dmm", None, True),
        ("ddd-004", "dmm", None, True),
        ("EEE-005", "dmm", 5, True),
        ("EEE-005", "dmm", None, True),
    ]
    assert (await fill_unowned_owners(store, films)).filled == []
    await store.close()


@pytest.mark.asyncio
async def test_startup_fill_runs_once_and_records_what_it_filled(repo: Repository, tmp_path: Path) -> None:
    store = SourcesStore(tmp_path / SOURCES_DB_NAME)
    lineage = LineageStore(tmp_path / "lineage.db")
    assert await fill_snapshot_owners(repo, store, lineage) is None  # 还没有来源库: 不记做过
    film = await repo.upsert_metadata("AAA-001", title="甲")
    await _write(store, "AAA-001", "甲")
    out = await fill_snapshot_owners(repo, store, lineage)
    assert out is not None and len(out.filled) == 1
    assert await _owners(store) == [("AAA-001", "dmm", film.id, True)]
    assert await lineage.repair_applied(REPAIR_NAME)
    await _write(store, "AAA-001", "后来的", site="javbus")
    assert await fill_snapshot_owners(repo, store, lineage) is None
    await store.close()
    await lineage.close()
