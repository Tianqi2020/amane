"""系列清单作品补日文标题 (真实 SQLite)."""

from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from zlib import crc32

import pytest

from amane.compilation.avbase import AvbaseWork
from amane.compilation.lookup import RETRY_AFTER, plan_title_lookups
from amane.compilation.store import COMPILATION_DB_NAME, CompilationStore
from amane.config import HotSettings
from amane.crawlers.models import SeriesWork
from amane.crawlers.series_kinds import RULE_VERSION
from amane.crawlers.sites.avbase import AvbaseCrawler
from amane.db.discard import DiscardRecord
from amane.db.models import SeriesCatalogWork, SeriesKindSource, SeriesWorkKind
from amane.db.repos.series_catalogs import WorkKindUpdate
from amane.db.repository import Repository
from amane.handlers.compilation_sync import CompilationSyncHandler, CompilationSyncPayload
from amane.handlers.series_classify import SeriesKindClassifier
from amane.handlers.series_titles import fill_series_titles

from ..compilation.fakes import FakeClient

NOW = datetime(2026, 1, 1, tzinfo=UTC)


def _work(number: str, **values: Any) -> SeriesWork:
    values.setdefault("title", f"English {number}")
    values.setdefault("release", "2020-05-01")
    return SeriesWork(number=number, **values)


async def _catalog(repo: Repository, *works: SeriesWork) -> int:
    seed = f"SEED-{crc32(b'series'):010d}"
    await repo.upsert_metadata(seed, series="系列")
    ref = next(ref for ref in await repo.list_series_without_catalog() if ref.name == "系列")
    catalog = await repo.link_series_catalog(ref.id, "100", "系列")
    meta = await repo.get_metadata_by_number(seed)
    assert catalog.id is not None and meta is not None and meta.id is not None
    await repo.delete_metadata(meta.id)
    await repo.apply_series_works(catalog.id, list(works))
    return catalog.id


async def _rows(repo: Repository, catalog_id: int) -> dict[str, SeriesCatalogWork]:
    return {row.number: row for row in await repo.list_series_catalog_works(catalog_id)}


def _found(number: str, title: str = "日本語の題名", release: str | None = "2020-05-01", *actors: str) -> AvbaseWork:
    return AvbaseWork(number, "", title=title, release=release, actors=actors, fetched_at="2026-01-01")


async def _fill(repo: Repository, *works: AvbaseWork) -> list[str]:
    return await fill_series_titles(repo, works, SeriesKindClassifier(repo))


@pytest.mark.asyncio(loop_scope="function")
async def test_library_title_comes_first_and_discarded_films_do_not_count(repo: Repository) -> None:
    catalog_id = await _catalog(repo, _work("AAA-001"), _work("AAA-002"), _work("AAA-003"))
    await repo.upsert_metadata("AAA-001", title="片庫の題名")
    await repo.upsert_metadata("24AAA-002", title="別の写法の題名")
    await repo.upsert_metadata("AAA-003", title="捨てた題名")
    discarded = await repo.get_metadata_by_number("AAA-003")
    assert discarded is not None and discarded.id is not None
    await repo.apply_metadata_discard(discarded.id, DiscardRecord(reasons=["x"], comment="c", archives=[]), [])

    left = await _fill(repo, _found("AAA-001", "avbase の題名"))

    rows = await _rows(repo, catalog_id)
    titles = sorted(row.title or "" for row in rows.values())
    assert titles == sorted(["片庫の題名", "別の写法の題名", "English AAA-003"])
    assert left == ["AAA-003"]


@pytest.mark.asyncio(loop_scope="function")
async def test_the_only_library_film_is_refused_when_release_dates_conflict(repo: Repository) -> None:
    catalog_id = await _catalog(repo, _work("AAA-001", release="2014-05-01"), _work("AAA-002", actors=["篠田ゆう"]))
    await repo.upsert_metadata("AAA-001", title="十年後の別の作品", release="2024-05-01")
    await repo.upsert_metadata("AAA-002", title="片庫の題名", release="2020-05-01", actors=["別名の表記"])

    left = await _fill(repo)

    rows = await _rows(repo, catalog_id)
    assert (rows["AAA-001"].title, rows["AAA-002"].title) == ("English AAA-001", "片庫の題名")
    assert left == ["AAA-001"]


@pytest.mark.asyncio(loop_scope="function")
async def test_filling_titles_does_not_ask_the_llm_or_touch_other_kinds(repo: Repository) -> None:
    class Judge:
        def __init__(self) -> None:
            self.asked = 0

        async def judge(self, questions: object) -> None:
            self.asked += 1

    catalog_id = await _catalog(repo, _work("AAA-001"), _work("KWD-001", title="ベストの題名"))
    other = (await _rows(repo, catalog_id))["KWD-001"]
    assert other.id is not None
    # 旧规则版本下大模型的判定: 问大模型又问不到时会被冲成「正片、待判定」
    old = WorkKindUpdate(
        other.id, SeriesWorkKind.COMPILATION, SeriesKindSource.LLM, "以前的判定", None, RULE_VERSION - 1
    )
    await repo.apply_series_work_kinds([old])
    before = (await _rows(repo, catalog_id))["KWD-001"].model_dump()
    judge = Judge()

    await fill_series_titles(repo, [_found("AAA-001")], SeriesKindClassifier(repo, judge))  # type: ignore[arg-type]

    rows = await _rows(repo, catalog_id)
    assert rows["AAA-001"].title == "日本語の題名"
    assert judge.asked == 0
    assert rows["KWD-001"].model_dump() == before


@pytest.mark.asyncio(loop_scope="function")
async def test_cached_title_needs_the_same_film(repo: Repository) -> None:
    catalog_id = await _catalog(
        repo,
        _work("AAA-001", actors=["篠田ゆう"]),  # 演员与发售日都对得上
        _work("AAA-002", actors=["篠田ゆう"]),  # 都对不上
        _work("AAA-003"),  # 没写演员, 发售日对得上: 演员一并补上
        _work("AAA-004"),  # 没写演员, 发售日对不上
        _work("AAA-005", release=None),  # 没有可比的依据
        _work("AAA-006", actors=["椿かなり"]),  # 缓存里只有英文: 保留
    )

    left = await _fill(
        repo,
        _found("AAA-001", "一の題名", "2020-05-01", "篠田ゆう"),
        _found("AAA-002", "二の題名", "2009-01-01", "別の人"),
        _found("AAA-003", "三の題名", "2020-05-03", "椿かなり"),
        _found("AAA-004", "四の題名", "2009-01-01", "椿かなり"),
        _found("AAA-005", "五の題名", "2020-05-01"),
        _found("AAA-006", "Only English", "2020-05-01", "椿かなり"),
    )

    rows = await _rows(repo, catalog_id)
    assert [rows[f"AAA-00{n}"].title for n in range(1, 7)] == [
        "一の題名",
        "English AAA-002",
        "三の題名",
        "English AAA-004",
        "English AAA-005",
        "English AAA-006",
    ]
    assert rows["AAA-001"].actors == ["篠田ゆう"]
    assert rows["AAA-002"].actors == ["篠田ゆう"]
    assert rows["AAA-003"].actors == ["椿かなり"]
    assert rows["AAA-004"].actors == []
    assert rows["AAA-003"].release == "2020-05-01"
    assert left == ["AAA-002", "AAA-004", "AAA-005", "AAA-006"]


@pytest.mark.asyncio(loop_scope="function")
async def test_refresh_keeps_the_japanese_title_and_a_second_run_changes_nothing(repo: Repository) -> None:
    works = [_work("AAA-001")]
    catalog_id = await _catalog(repo, *works)
    await _fill(repo, _found("AAA-001"))
    before = (await _rows(repo, catalog_id))["AAA-001"].model_dump()

    assert await _fill(repo, _found("AAA-001", "後から変わった題名")) == []
    await repo.apply_series_works(catalog_id, works)

    after = (await _rows(repo, catalog_id))["AAA-001"].model_dump()
    assert after == before
    assert after["title"] == "日本語の題名"


def test_title_lookups_skip_cached_recent_and_held_numbers() -> None:
    wanted = ["AAA-001", "AAA-001", "BBB-001", "CCC-001", "DDD-001", "EEE-001"]
    fresh = NOW.isoformat()
    stale = (NOW - RETRY_AFTER - timedelta(days=1)).isoformat()
    looked = {"titles:BBB-001": fresh, "CCC-001": fresh, "titles:EEE-001": stale, "covers:EEE-001": fresh}

    queries = plan_title_lookups(wanted, [_found("AAA-001")], looked, now=NOW, held={"DDD-001"})

    assert [(q.term, q.mark) for q in queries] == [("EEE-001", "titles:EEE-001")]


@pytest.mark.asyncio(loop_scope="function")
async def test_sync_asks_avbase_within_the_request_limit(repo: Repository, tmp_path: Path) -> None:
    catalog_id = await _catalog(repo, _work("AAA-001"), _work("BBB-001"))
    client = FakeClient({})

    class Factory:
        async def get(self, name: str) -> AvbaseCrawler:
            return AvbaseCrawler(client)  # type: ignore[arg-type]

    hot = HotSettings.model_validate({"compilation": {"lookup_requests": 1}})
    handler = CompilationSyncHandler(repo, hot, Factory(), data_dir=tmp_path)  # type: ignore[arg-type]

    outcome = await handler.handle(CompilationSyncPayload())

    assert outcome.success and outcome.result is not None
    assert client.asked == ["AAA-001"]
    assert outcome.result.pending == 1
    store = CompilationStore(tmp_path / COMPILATION_DB_NAME)
    assert "titles:AAA-001" in await store.lookups()
    await store.close()
    assert (await _rows(repo, catalog_id))["AAA-001"].title == "English AAA-001"
