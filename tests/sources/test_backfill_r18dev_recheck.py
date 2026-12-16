"""SOURCES_BACKFILL 的 ``r18dev_recheck``: 按刮削的方式构造查询 (年份线索), 版本对不上不写快照, 查不到只记尝试."""

from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock

import pytest
import pytest_asyncio

from amane.crawlers.http import HttpClient
from amane.crawlers.r18dev import R18Repository
from amane.crawlers.r18dev.models import R18Video, R18VideoDetail
from amane.crawlers.sites.r18dev import R18DevCrawler
from amane.db.repository import Repository
from amane.handlers import SourcesBackfillHandler, SourcesBackfillPayload
from amane.lineage import append_only as ao
from amane.sources import RAW_PAGES_DB_NAME, SOURCES_DB_NAME, RawPageStore, SourcesStore
from amane.sources import runtime as sources_runtime


class _FakeDb:
    @asynccontextmanager
    async def session(self) -> AsyncIterator[object]:  # 查询本身被换成假的, 这里只要能开关会话
        yield object()


class _Factory:
    def __init__(self, crawler: R18DevCrawler) -> None:
        self._crawler = crawler

    async def get_crawlers(self, names: list[str]) -> dict[str, R18DevCrawler]:
        return {"r18dev": self._crawler}


def _detail(content_id: str) -> R18VideoDetail:
    return R18VideoDetail(
        video=R18Video(content_id=content_id, dvd_id="SSIS-497", title_ja="タイトル", title_en="Title")
    )


@pytest_asyncio.fixture
async def store(tmp_path: Path):
    pages = RawPageStore(tmp_path / RAW_PAGES_DB_NAME)
    sources = SourcesStore(tmp_path / SOURCES_DB_NAME, pages)
    sources_runtime.set_store(sources)
    yield sources
    sources_runtime.set_store(None)
    await sources.close()
    await pages.close()


def _handler(repo: Repository) -> tuple[SourcesBackfillHandler, list[int | None]]:
    years: list[int | None] = []
    crawler = R18DevCrawler(HttpClient(web=AsyncMock()), db=_FakeDb())  # type: ignore[arg-type]
    return SourcesBackfillHandler(repo, data_dir=None, factory=_Factory(crawler)), years  # type: ignore[arg-type]


async def _movie(repo: Repository, content_id: str = "ssis00497") -> int:
    raw: dict[str, dict[str, object]] = {"r18dev:jp": {"number": "SSIS-497", "title": "旧", "external_id": content_id}}
    meta = await repo.upsert_metadata("SSIS-497", title="T", release="2021-05-01", raw=raw)
    assert meta.id is not None
    return meta.id


def _payload(**extra: Any) -> SourcesBackfillPayload:
    return SourcesBackfillPayload(
        site_keys=["r18dev:jp"], include_archive=False, include_resources=False, r18dev_recheck=True, **extra
    )


async def _attempts(store: SourcesStore) -> list[str]:
    return [r["reason"] for r in await ao.history_rows(await store.connection(), "fetch_attempts")]


async def _snapshots(store: SourcesStore) -> list[dict]:
    """这次重查写的快照 (回填 raw 本身写的行 ``source`` 不是 r18dev_recheck)."""
    rows = await ao.history_rows(await store.connection(), "snapshots")
    return [r for r in rows if r["source"] == "r18dev_recheck"]


@pytest.mark.asyncio(loop_scope="function")
async def test_same_edition_is_recorded_as_a_real_observation_with_the_release_year_as_hint(
    repo: Repository, store: SourcesStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    await _movie(repo)
    seen: list[tuple[str, int | None]] = []

    async def fake(
        self: R18Repository, number: str, year: int | None = None, file_duration: object = None, hint: object = None
    ):
        seen.append((number, year))
        return _detail("ssis00497")

    monkeypatch.setattr(R18Repository, "get_detail", fake)
    handler, _ = _handler(repo)
    res = await handler.handle(_payload())
    assert res.success and res.result is not None
    assert (res.result.r18dev_rechecked, res.result.r18dev_edition_mismatch, res.result.r18dev_recheck_missing) == (
        1,
        0,
        0,
    )
    assert seen == [("SSIS-497", 2021)]  # 年份线索取自发行日期, 不是只给番号
    rows = await _snapshots(store)
    assert [r["site_key"] for r in rows] == ["r18dev:jp"] and rows[0]["source"] == "r18dev_recheck"
    assert await _attempts(store) == []


@pytest.mark.asyncio(loop_scope="function")
async def test_other_edition_is_not_written_as_a_snapshot(
    repo: Repository, store: SourcesStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    """镜像库里同号查到的是另一版 (内容 id 对不上): 不写快照, 只记 ``edition_mismatch`` 尝试."""
    await _movie(repo, content_id="ssis00497")

    async def fake(
        self: R18Repository, number: str, year: int | None = None, file_duration: object = None, hint: object = None
    ):
        return _detail("1ssis00497v")

    monkeypatch.setattr(R18Repository, "get_detail", fake)
    handler, _ = _handler(repo)
    res = await handler.handle(_payload())
    assert res.result is not None and res.result.r18dev_edition_mismatch == 1
    assert await _snapshots(store) == []
    assert await _attempts(store) == ["edition_mismatch"]


@pytest.mark.asyncio(loop_scope="function")
async def test_not_in_mirror_records_only_an_attempt(
    repo: Repository, store: SourcesStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    await _movie(repo)

    async def fake(
        self: R18Repository, number: str, year: int | None = None, file_duration: object = None, hint: object = None
    ):
        return None

    monkeypatch.setattr(R18Repository, "get_detail", fake)
    handler, _ = _handler(repo)
    res = await handler.handle(_payload())
    assert res.result is not None and res.result.r18dev_recheck_missing == 1
    assert await _snapshots(store) == []
    assert await _attempts(store) == ["r18dev_not_in_mirror"]


@pytest.mark.asyncio(loop_scope="function")
async def test_after_id_resumes_past_already_processed_movies(
    repo: Repository, store: SourcesStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    first = await _movie(repo)
    calls: list[str] = []

    async def fake(
        self: R18Repository, number: str, year: int | None = None, file_duration: object = None, hint: object = None
    ):
        calls.append(number)
        return _detail("ssis00497")

    monkeypatch.setattr(R18Repository, "get_detail", fake)
    handler, _ = _handler(repo)
    done = await handler.handle(_payload(r18dev_after_id=first))
    assert done.result is not None and done.result.r18dev_rechecked == 0 and calls == []
    full = await handler.handle(_payload())
    assert full.result is not None and full.result.r18dev_rechecked == 1 and full.result.r18dev_last_id == first
