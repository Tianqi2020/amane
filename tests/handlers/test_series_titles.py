"""系列清单作品补日文标题 (真实 SQLite)."""

from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock
from zlib import crc32

import pytest

from amane.compilation.avbase import AvbaseWork
from amane.compilation.lookup import RETRY_AFTER, plan_javbus_lookups, plan_title_lookups
from amane.compilation.store import COMPILATION_DB_NAME, CompilationStore
from amane.config import HotSettings
from amane.crawlers.models import MediaMetadata, SearchQuery, SeriesWork, film_actors
from amane.crawlers.series_facts import WorkFact
from amane.crawlers.series_kinds import RULE_VERSION, KindEntry, classify_kinds
from amane.crawlers.sites.avbase import AvbaseCrawler
from amane.crawlers.sites.javbus import JavBusCrawler
from amane.db.discard import DiscardRecord
from amane.db.models import SeriesCatalogWork, SeriesKindSource, SeriesWorkKind
from amane.db.repos.series_catalogs import WorkKindUpdate
from amane.db.repository import Repository
from amane.handlers.compilation_sync import CompilationSyncHandler, CompilationSyncPayload
from amane.handlers.series_classify import SeriesKindClassifier
from amane.handlers.series_titles import JavbusReport, fetch_javbus_titles, fill_series_titles
from amane.net.errors import FailureKind, FailureReason, RequestError, RequestFailure, SourceError

from ..compilation.fakes import FakeClient
from ..crawlers.driven import http_client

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
    assert outcome.result.pending == 2  # BBB-001 还没问 avbase, AAA-001 还没问 javbus
    store = CompilationStore(tmp_path / COMPILATION_DB_NAME)
    assert "titles:AAA-001" in await store.lookups()
    await store.close()
    assert (await _rows(repo, catalog_id))["AAA-001"].title == "English AAA-001"


class _Javbus:
    def __init__(self, pages: dict[str, MediaMetadata | Exception]) -> None:
        self.pages = pages
        self.asked: list[str] = []

    async def fetch(self, query: SearchQuery) -> MediaMetadata | None:
        self.asked.append(query.number)
        page = self.pages.get(query.number)
        if isinstance(page, Exception):
            raise page
        return page


def _page(
    number: str,
    title: str = "日本語の題名",
    release: str | None = "2020-05-01",
    runtime: int | None = None,
    *names: str,
) -> MediaMetadata:
    return MediaMetadata(
        number=number, title=f"{number} {title}", release=release, runtime=runtime, actors=film_actors(names)
    )


async def _javbus(
    repo: Repository, tmp_path: Path, crawler: _Javbus, *numbers: str, limit: int = 100
) -> tuple[JavbusReport, dict[str, str]]:
    store = CompilationStore(tmp_path / COMPILATION_DB_NAME)
    try:
        report = await fetch_javbus_titles(
            repo,
            crawler,  # type: ignore[arg-type]
            store,
            list(numbers),
            SeriesKindClassifier(repo),
            limit=limit,
        )
        return report, await store.lookups()
    finally:
        await store.close()


@pytest.mark.asyncio(loop_scope="function")
async def test_javbus_title_needs_the_same_date_and_runtime(repo: Repository, tmp_path: Path) -> None:
    catalog_id = await _catalog(repo, _work("AAA-001"), _work("AAA-002"), _work("AAA-003"), _work("AAA-004"))
    rows = await _rows(repo, catalog_id)
    ids = [rows[n].id for n in ("AAA-001", "AAA-003")]
    await repo.save_series_work_facts([WorkFact(i, None, None, [], 144) for i in ids if i is not None])
    crawler = _Javbus(
        {
            "AAA-001": _page("AAA-001", runtime=145),
            "AAA-002": _page("AAA-002", release="2009-01-01"),  # 同号不同年
            "AAA-003": _page("AAA-003", runtime=480),  # 片长差很多
        }
    )

    report, looked = await _javbus(repo, tmp_path, crawler, "AAA-001", "AAA-002", "AAA-003", "AAA-004")

    rows = await _rows(repo, catalog_id)
    assert [rows[f"AAA-00{n}"].title for n in range(1, 5)] == [
        "日本語の題名",
        "English AAA-002",
        "English AAA-003",
        "English AAA-004",
    ]
    assert (report.pending, report.stopped) == (0, None)
    assert sorted(term for term in looked if term.startswith("javbus")) == [f"javbus:AAA-00{n}" for n in range(2, 5)]


@pytest.mark.asyncio(loop_scope="function")
async def test_blocked_javbus_stops_without_marking(repo: Repository, tmp_path: Path) -> None:
    await _catalog(repo, _work("AAA-001"), _work("AAA-002"))
    crawler = _Javbus({"AAA-001": SourceError(FailureReason.AGE_VERIFICATION)})

    report, looked = await _javbus(repo, tmp_path, crawler, "AAA-001", "AAA-002")

    assert crawler.asked == ["AAA-001"]
    assert report.stopped is not None
    assert report.pending == 2
    assert looked == {}


@pytest.mark.asyncio(loop_scope="function")
async def test_javbus_requests_stay_within_the_limit(repo: Repository, tmp_path: Path) -> None:
    await _catalog(repo, _work("AAA-001"), _work("AAA-002"))
    crawler = _Javbus({})

    report, _ = await _javbus(repo, tmp_path, crawler, "AAA-001", "AAA-002", limit=3)

    assert crawler.asked == ["AAA-001"]
    assert (report.requests, report.pending) == (2, 1)


@pytest.mark.asyncio(loop_scope="function")
async def test_javbus_cast_replaces_a_disjoint_one_and_refresh_keeps_it(repo: Repository, tmp_path: Path) -> None:
    wrong = ["篠田ゆう", "椿かなり"]
    works = [_work(f"AAA-00{n}", actors=wrong) for n in (1, 2, 3)]
    catalog_id = await _catalog(repo, *works)
    title = "監禁 あいださくら 桜ちずる"
    crawler = _Javbus(
        {
            "AAA-001": _page("AAA-001", title, "2020-05-01", None, "あいださくら", "桜ちずる(別名)"),
            "AAA-002": _page("AAA-002", title, "2020-05-01", None, "あいださくら", "有賀あり"),  # 有一位不在标题里
            "AAA-003": _page("AAA-003", title, "2020-05-01", None, "あいださくら", "桜ちずる", "椿かなり"),
        }
    )

    await _javbus(repo, tmp_path, crawler, "AAA-001", "AAA-002", "AAA-003")
    await repo.apply_series_works(catalog_id, works)

    rows = await _rows(repo, catalog_id)
    assert rows["AAA-001"].actors == ["あいださくら", "桜ちずる"]
    assert rows["AAA-001"].title == title
    assert rows["AAA-002"].actors == wrong
    assert rows["AAA-003"].actors == wrong


def test_javbus_waits_until_avbase_has_been_asked() -> None:
    looked = {"titles:BBB-001": NOW.isoformat(), "javbus:CCC-001": NOW.isoformat(), "titles:CCC-001": NOW.isoformat()}

    wanted = ["AAA-001", "BBB-001", "CCC-001", "DDD-001"]

    assert plan_javbus_lookups(wanted, [_found("AAA-001")], looked, now=NOW) == ["AAA-001", "BBB-001"]


@pytest.mark.parametrize(
    ("title", "compilation"),
    [
        ("一般男女モニタリングAV 完全撮り下ろし2枚組8時間！お泊りミッション", False),  # DVDMS-155
        ("限定新企画9つをドーンとALL新作撮り下ろし！！ 2枚組8時間", False),  # DVDES-661
        ("歴代美熟女100人100SEX 24時間 大人気美熟女10人分の撮り下ろしSEXも収録！！", True),  # JUSD-539
        ("新作撮り下ろし150分+超選りすぐり！過去作12本330分！2枚組！計8時間の永久保存版！！", True),  # DVDES-474
        ("撮り下ろし総勢15名！3タイトル収録の大増量9時間55分SP", True),  # SDMM-220
        ("撮り下ろし総勢15名！真夏のビーチ 3タイトル収録の大増量9時間45分SP", True),  # SDMM-187
        ("素人ビキニ娘12名撮り下ろし！2タイトル収録の8時間45分SP", True),  # SDMM-147
        ("完全撮り下ろし映像つき 傑作選 2枚組8時間", True),
    ],
)
def test_all_new_footage_is_not_a_compilation_by_volume_count(title: str, compilation: bool) -> None:
    categories = (6003,) if "歴代" in title else ()  # JUSD-539 靠分类
    outcome = classify_kinds([KindEntry("AAA-001", None, title, "2020-05-01", 480, categories, ())])

    verdict = outcome.verdicts.get("AAA-001")
    assert (verdict is not None and verdict.kind is SeriesWorkKind.COMPILATION) is compilation


def _real_javbus(pages: dict[str, str | int]) -> JavBusCrawler:
    """真爬虫, 假出站: 按网址结尾给网页或 HTTP 状态码, 没写的一律 404."""

    async def get_text(url: str, **kwargs: object) -> str:
        answer = next((page for end, page in pages.items() if url.split("&", 1)[0].endswith(end)), 404)
        if isinstance(answer, str):
            return answer
        failure = RequestFailure(kind=FailureKind.HTTP_STATUS, status=answer, message=f"HTTP {answer}")
        raise RequestError(url, failure)

    web = AsyncMock()
    web.get_text.side_effect = get_text
    return JavBusCrawler(client=http_client(web))


def _detail(number: str) -> str:
    return f"""<html><body><h3>{number} 日本語の題名</h3>
<p><span class="header">識別碼:</span> <span>{number}</span></p>
<p><span class="header">發行日期:</span> 2020-05-01</p>
<a class="movie-box" href="/x"></a></body></html>"""


@pytest.mark.asyncio(loop_scope="function")
async def test_unreadable_javbus_pages_are_retried_soon_not_recorded_as_missing(
    repo: Repository, tmp_path: Path
) -> None:
    numbers = [f"AAA-00{n}" for n in range(1, 6)]
    catalog_id = await _catalog(repo, *(_work(n) for n in numbers))
    crawler = _real_javbus(
        {
            "/AAA-001": _detail("AAA-001"),
            "/search/AAA-002": "<html><body>改版后的检索页</body></html>",
            "/AAA-003": '<h3>AAA-003 半截页</h3><a class="movie-box" href="/x"></a>',  # 没有識別碼
            "/AAA-004": 500,
            "/search/AAA-004": 500,
        }
    )

    report, looked = await _javbus(repo, tmp_path, crawler, *numbers)  # type: ignore[arg-type]

    assert report.stopped is None
    assert sorted(looked) == ["javbus-retry:AAA-002", "javbus-retry:AAA-003", "javbus-retry:AAA-004", "javbus:AAA-005"]
    assert (await _rows(repo, catalog_id))["AAA-001"].title == "日本語の題名"
    found = [_found(n) for n in numbers[1:]]
    now = datetime.now(UTC)
    assert plan_javbus_lookups(numbers[1:], found, looked, now=now) == []
    assert plan_javbus_lookups(numbers[1:], found, looked, now=now + timedelta(days=2)) == numbers[1:4]


@pytest.mark.parametrize(
    ("page", "asked"),
    [
        ('<form action="/doc/driver-verify"></form>', 1),  # 验证页: 立即停
        (429, 1),
        (503, 3),  # 连续三个番号服务器错误才停
    ],
)
@pytest.mark.asyncio(loop_scope="function")
async def test_javbus_stops_when_the_site_is_unwell(
    repo: Repository, tmp_path: Path, page: str | int, asked: int
) -> None:
    numbers = [f"AAA-00{n}" for n in range(1, 5)]
    await _catalog(repo, *(_work(n) for n in numbers))
    crawler = _real_javbus({f"/search/{n}": page for n in numbers})

    report, looked = await _javbus(repo, tmp_path, crawler, *numbers)  # type: ignore[arg-type]

    assert report.stopped is not None
    assert report.pending == 4 - (asked - 1)
    assert len(looked) == asked - 1


@pytest.mark.asyncio(loop_scope="function")
async def test_sync_still_asks_javbus_when_avbase_is_blocked(repo: Repository, tmp_path: Path) -> None:
    catalog_id = await _catalog(repo, _work("AAA-001"), _work("BBB-001"))
    store = CompilationStore(tmp_path / COMPILATION_DB_NAME)
    await store.mark_looked_up(["titles:AAA-001"])
    await store.close()
    avbase = AvbaseCrawler(FakeClient({"BBB-001": "<html></html>"}))  # type: ignore[arg-type]
    javbus = _real_javbus({"/AAA-001": _detail("AAA-001")})

    class Factory:
        async def get(self, name: str) -> AvbaseCrawler | JavBusCrawler:
            return javbus if name == "javbus" else avbase

    handler = CompilationSyncHandler(repo, HotSettings(), Factory(), data_dir=tmp_path)  # type: ignore[arg-type]

    outcome = await handler.handle(CompilationSyncPayload())

    assert outcome.success and outcome.result is not None
    assert outcome.result.stopped is not None
    assert (await _rows(repo, catalog_id))["AAA-001"].title == "日本語の題名"


@pytest.mark.parametrize(
    "incoming",
    [
        ["あいださくら", "新しい人"],  # 有重合
        ["有賀あり", "ありさ"],  # 标题作证
    ],
)
@pytest.mark.asyncio(loop_scope="function")
async def test_refresh_still_updates_a_named_cast(repo: Repository, incoming: list[str]) -> None:
    title = "監禁 あいださくら 桜ちずる ありさ 有賀あり"
    catalog_id = await _catalog(repo, _work("AAA-001", title=title, actors=["あいださくら", "桜ちずる"]))

    await repo.apply_series_works(catalog_id, [_work("AAA-001", actors=incoming)])

    assert (await _rows(repo, catalog_id))["AAA-001"].actors == incoming
