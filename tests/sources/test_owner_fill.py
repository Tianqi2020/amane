"""(Q499) 没归属的影片当前快照按番号补归属: 只填番号对应唯一条目的行, 补完各片读到的快照不变."""

from __future__ import annotations

import json
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING

import pytest

from amane.aggregate.models import SiteObservation
from amane.db import raw_archive
from amane.db.raw_archive import set_archive_dir
from amane.lineage import append_only as ao
from amane.lineage.store import LineageStore
from amane.sources import SOURCES_DB_NAME, SourcesStore
from amane.sources.owner_fill import (
    FILL_KIND,
    REPAIR_NAME,
    ArchiveFailed,
    fill_snapshot_owners,
    fill_unowned_owners,
    revert_owner_fill,
)

if TYPE_CHECKING:
    from amane.db.repository import Repository

NOW = datetime(2026, 12, 12, 1, 0, tzinfo=UTC)


@pytest.fixture(autouse=True)
def _archive(tmp_path: Path):
    """补归属前要写归档: 没配归档目录就不补."""
    set_archive_dir(tmp_path / "archive")
    yield
    set_archive_dir(None)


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


@pytest.mark.asyncio
async def test_nothing_is_filled_until_the_row_list_is_archived(repo: Repository, tmp_path: Path) -> None:
    store = SourcesStore(tmp_path / SOURCES_DB_NAME)
    lineage = LineageStore(tmp_path / "lineage.db")
    film = await repo.upsert_metadata("AAA-001", title="甲")
    await _write(store, "AAA-001", "甲")
    (tmp_path / "blocked").write_text("x", encoding="utf-8")  # 归档目录是个文件: 写不进
    set_archive_dir(tmp_path / "blocked")
    with pytest.raises(ArchiveFailed):
        await fill_snapshot_owners(repo, store, lineage)
    assert await _owners(store) == [("AAA-001", "dmm", None, True)]
    assert not await lineage.repair_applied(REPAIR_NAME)
    set_archive_dir(tmp_path / "archive")
    out = await fill_snapshot_owners(repo, store, lineage)
    assert out is not None
    assert await _owners(store) == [("AAA-001", "dmm", film.id, True)]
    (file,) = (tmp_path / "archive").glob("raw-snapshots-*.jsonl")
    lines = [json.loads(line) for line in file.read_text(encoding="utf-8").splitlines()]
    assert [line["pairs"] for line in lines if line["kind"] == "snapshot_owner:v1"] == [[[out.filled[0], film.id]]]
    await store.close()
    await lineage.close()


@pytest.mark.asyncio
async def test_q499_no_unowned_current_row_remains_for_single_films(tmp_path: Path) -> None:
    """(Q499) 番号只对应一部片的当前行补完后都有归属."""
    store = SourcesStore(tmp_path / SOURCES_DB_NAME)
    for number in ("AAA-001", "BBB-002"):
        await _write(store, number, "标题")
    await fill_unowned_owners(store, [(1, "AAA-001"), (2, "BBB-002")])

    assert [row[2] for row in await _owners(store) if row[3]] == [1, 2]


@pytest.mark.asyncio
async def test_revert_clears_only_what_the_last_listing_still_owns(tmp_path: Path) -> None:
    """Q546: 退回只清最后一条清单里、现值仍是清单片号的行; 先前没生效的清单不算."""
    store = SourcesStore(tmp_path / SOURCES_DB_NAME)
    await store.record_observations(
        subject_kind="movie",
        subject_key="AAA-001",
        observations=[
            SiteObservation(key="dmm", payload={"number": "AAA-001", "title": "甲"}, detail_url=None, fetched_at=NOW)
        ],
    )
    archive = tmp_path / "archive"
    assert raw_archive.archive_rows([{"kind": FILL_KIND, "pairs": [[1, 99]]}])  # 提交失败留下的清单
    out = await fill_unowned_owners(store, [(5, "AAA-001")])

    assert await revert_owner_fill(store, archive, apply=False) == out.filled
    assert await _owners(store) == [("AAA-001", "dmm", 5, True)]
    assert await revert_owner_fill(store, archive) == out.filled
    assert await _owners(store) == [("AAA-001", "dmm", None, True)]
    assert await revert_owner_fill(store, archive) == []
    await store.close()
