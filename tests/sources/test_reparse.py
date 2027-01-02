"""用存着的原文重新解析: 只读存档网页, 不联网; 有变化写新快照取代旧的, 缺页或字段变空保留旧的. 番号与名字都是编的."""

from __future__ import annotations

import json
from collections.abc import AsyncIterator
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest
import pytest_asyncio
from curl_cffi.requests import AsyncSession

from amane.aggregate.models import FetchAttempt, SiteObservation
from amane.crawlers.http import CapturedPage
from amane.crawlers.r18dev.models import R18Person, R18Video, R18VideoDetail
from amane.db.repository import Repository
from amane.handlers.rule_rerun import fewer_actors, reparse_sites
from amane.lineage.rule_changes import RULE_CHANGES
from amane.lineage.rule_changes_movie import MOVIE_RULES_REFETCH, MOVIE_RULES_REPARSE
from amane.lineage.store import LineageStore
from amane.sources import RAW_PAGES_DB_NAME, SOURCES_DB_NAME, RawPageStore, SourcesStore, reparse
from amane.sources.reparse import SUPPORTED_SITES, reparse_movies
from amane.sources.reparse_sync import sync_all_reparsed, sync_reparsed
from amane.sources.store import decode_payload

STAMP = datetime(2030, 1, 2, 3, 4, 5, tzinfo=UTC)
HMV_URL = "https://www.hmv.co.jp/item_1"


@pytest.fixture(autouse=True)
def no_network(monkeypatch: pytest.MonkeyPatch) -> None:
    async def refuse(*_args: object, **_kwargs: object) -> None:
        raise AssertionError("重新解析发出了网络请求")

    monkeypatch.setattr(AsyncSession, "request", refuse)


@pytest_asyncio.fixture
async def sources(tmp_path: Path) -> AsyncIterator[SourcesStore]:
    store = SourcesStore(tmp_path / SOURCES_DB_NAME, RawPageStore(tmp_path / RAW_PAGES_DB_NAME))
    yield store
    await store.close()


@pytest_asyncio.fixture
async def lineage(tmp_path: Path) -> AsyncIterator[LineageStore]:
    store = LineageStore(tmp_path / "lineage.db")
    yield store
    await store.close()


def _page(url: str, body: str, **extra: Any) -> CapturedPage:
    return CapturedPage(
        method="GET",
        url=url,
        final_url=None,
        http_status=200,
        content_type="text/html",
        fetched_at=STAMP,
        rendered=False,
        truncated=False,
        body=body.encode("cp932" if "hmv.co.jp" in url else "utf-8"),
        **extra,
    )


async def _record(
    sources: SourcesStore, key: str, payload: dict[str, Any], url: str, pages: list[CapturedPage]
) -> None:
    await sources.record_observations(
        subject_kind="movie",
        subject_key=str(payload["number"]),
        observations=[SiteObservation(key=key, payload=payload, detail_url=url, fetched_at=STAMP, pages=pages)],
        metadata_id=1,
    )


async def _current(sources: SourcesStore) -> list[tuple[int, dict[str, Any], int]]:
    conn = await sources.connection()
    async with conn.execute(
        "SELECT id, payload, (SELECT COUNT(*) FROM page_fetches p WHERE p.snapshot_id = s.id) FROM snapshots s "
        "WHERE superseded_by IS NULL ORDER BY id"
    ) as cursor:
        return [(row[0], decode_payload(row[1]), row[2]) for row in await cursor.fetchall()]


async def _reparse(sources: SourcesStore, lineage: LineageStore):
    return await reparse_movies(sources, lineage, sites=SUPPORTED_SITES, metadata_ids={1}, numbers=set())


def _hmv_page(fmt: str, plot: str) -> str:
    product = {"@type": "Product", "productID": "ZZZ001", "name": "テスト作品", "releaseDate": "2030-04-02"}
    return (
        f'<html><head><title>テスト作品</title><script type="application/ld+json">{json.dumps(product)}</script>'
        '</head><body><div><div><h2 class="heading">内容詳細</h2></div><div>'
        f'<p class="normalText">{plot}</p></div></div><div class="singleBasicInfo"><div class="listShort">'
        f'<div class="left">フォーマット</div><div class="right">{fmt}</div></div></div></body></html>'
    )


_HMV_OLD = {
    "number": "ZZZ-001",
    "title": "テスト作品",
    "plot": "紹介。収録時間: 110分",
    "release": "2030-04-02",
    "release_physical": "2030-04-02",
    "source_url": HMV_URL,
}


@pytest.mark.asyncio
async def test_changed_result_supersedes_the_old_snapshot_and_resumes(
    sources: SourcesStore, lineage: LineageStore
) -> None:
    await _record(sources, "hmv", _HMV_OLD, HMV_URL, [_page(HMV_URL, _hmv_page("DVD", "紹介。収録時間: 110分"))])
    [(old_id, _, _)] = await _current(sources)

    summary = await _reparse(sources, lineage)

    [(new_id, payload, pages)] = await _current(sources)
    assert (summary.updated, summary.fields["hmv:runtime"]) == (1, 1)
    assert new_id != old_id
    assert (payload["runtime"], pages) == (110, 1)
    again = await _reparse(sources, lineage)
    assert (again.skipped, again.checked) == (1, 0)


@pytest.mark.asyncio
async def test_missing_page_keeps_the_old_snapshot(sources: SourcesStore, lineage: LineageStore) -> None:
    other = "https://www.hmv.co.jp/item_2"
    await _record(sources, "hmv", _HMV_OLD, HMV_URL, [_page(other + "x", "<html></html>")])
    before = await _current(sources)

    summary = await _reparse(sources, lineage)

    assert (summary.kept, summary.updated) == (1, 0)
    assert await _current(sources) == before


@pytest.mark.asyncio
async def test_emptied_field_keeps_the_old_snapshot(sources: SourcesStore, lineage: LineageStore) -> None:
    await _record(
        sources, "hmv", {**_HMV_OLD, "series": "架空系列"}, HMV_URL, [_page(HMV_URL, _hmv_page("DVD", "紹介。"))]
    )
    before = await _current(sources)

    summary = await _reparse(sources, lineage)

    assert dict(summary.reasons) == {"hmv:字段变空": 1}
    assert await _current(sources) == before


@pytest.mark.asyncio
async def test_a_music_product_is_withdrawn(sources: SourcesStore, lineage: LineageStore) -> None:
    await _record(sources, "hmv", _HMV_OLD, HMV_URL, [_page(HMV_URL, _hmv_page("CD", "紹介。"))])

    summary = await _reparse(sources, lineage)

    [(_, payload, _)] = await _current(sources)
    assert summary.rejected == 1
    assert payload == {"number": "ZZZ-001", "source_url": HMV_URL}


@pytest.mark.asyncio
async def test_mirror_row_adds_person_ids_without_a_database(sources: SourcesStore, lineage: LineageStore) -> None:
    detail = R18VideoDetail(
        video=R18Video(content_id="zzz00001", dvd_id="ZZZ-001", title_ja="テスト作品"),
        actresses=[R18Person(id=4242, name_kanji="架空花子")],
    )
    old = {"number": "ZZZ-001", "title": "テスト作品", "actors": [{"name": "架空花子", "gender": "female"}]}
    row = _page(
        "r18dev://zzz00001?lang=jp",
        json.dumps(detail.model_dump(mode="json"), ensure_ascii=False),
        origin_kind="db",
    )
    await _record(sources, "r18dev:jp", old, "", [row])

    summary = await _reparse(sources, lineage)

    [(_, payload, _)] = await _current(sources)
    assert summary.updated == 1
    assert payload["actors"][0]["source_person_id"] == "4242"


def test_rule_rerun_reparses_the_sites_of_pending_rules() -> None:
    sites = reparse_sites(["PR425-parsers"], RULE_CHANGES)

    assert sites[0] == "r18dev"
    assert set(sites) <= set(SUPPORTED_SITES)
    assert reparse_sites([], RULE_CHANGES) == []


@pytest.mark.asyncio
async def test_reparsed_person_ids_reach_the_library(
    sources: SourcesStore, lineage: LineageStore, repo: Repository
) -> None:
    """从重新解析一直到 ``actor_site_ids``: 只多了编号的片重算判相同, 要靠这一步写进主库."""
    old = {"number": "ZZZ-001", "title": "テスト作品", "actors": [{"name": "架空花子", "gender": "female"}]}
    film = await repo.upsert_metadata("ZZZ-001", actors=["架空花子"], raw={"r18dev:jp": old})
    assert film.id is not None
    detail = R18VideoDetail(
        video=R18Video(content_id="zzz00001", dvd_id="ZZZ-001", title_ja="テスト作品"),
        actresses=[R18Person(id=4242, name_kanji="架空花子")],
    )
    row = _page(
        "r18dev://zzz00001?lang=jp",
        json.dumps(detail.model_dump(mode="json"), ensure_ascii=False),
        origin_kind="db",
    )
    await sources.record_observations(
        subject_kind="movie",
        subject_key="ZZZ-001",
        observations=[SiteObservation(key="r18dev:jp", payload=old, detail_url="", fetched_at=STAMP, pages=[row])],
        metadata_id=film.id,
    )
    await reparse_movies(sources, lineage, sites=["r18dev"], metadata_ids={film.id}, numbers=set())

    changed = await sync_reparsed(repo, sources, [film.id])

    assert changed == 1
    [ids] = (await repo.list_actor_site_ids()).values()
    assert ids == {"r18dev": {"4242"}}
    assert await sync_reparsed(repo, sources, [film.id]) == 0


@pytest.mark.parametrize(
    ("candidate", "held"),
    [(["架空花子"], True), (["架空花子", "架空月子"], False), (["架空花子", "架空 月子"], False)],
)
def test_fewer_actors_are_left_for_a_person(candidate: list[str], held: bool) -> None:
    detail = {"actors": {"stored": ["架空花子", "架空月子", "架空　花子"], "candidate": candidate}}

    assert fewer_actors(detail, ["actors"]) is held


_OFFICIAL_URL = "https://www.madonna-av.com/works/detail/zzz001"
_ARCHIVED_URL = f"https://web.archive.org/web/20210101000000id_/{_OFFICIAL_URL}"


@pytest.mark.asyncio
async def test_a_page_once_recorded_as_missing_is_recovered(sources: SourcesStore, lineage: LineageStore) -> None:
    """旧版式页当时记成「没有」: 现行解析认得出就从存着的原页补快照, 再跑一遍不重复补."""
    body = (
        '<html><head><meta property="og:title" content="テスト作品"></head><body>'
        "<dl><dt>監督</dt><dd>鈴木一郎</dd><dt>品番</dt><dd>ZZZ001</dd></dl></body></html>"
    )
    await sources.record_observations(
        subject_kind="movie",
        subject_key="ZZZ-001",
        observations=[],
        attempts=[
            FetchAttempt(
                key="wayback_official",
                outcome="miss",
                reason="not_found",
                fetched_at=STAMP,
                pages=[_page(_ARCHIVED_URL, body)],
            )
        ],
        metadata_id=1,
    )

    summary = await _reparse(sources, lineage)

    [(_, payload, pages)] = await _current(sources)
    assert (summary.recovered, payload["number"], payload["directors"], pages) == (1, "ZZZ-001", ["鈴木一郎"], 1)
    assert payload["source_url"] == f"https://web.archive.org/web/20210101000000/{_OFFICIAL_URL}"
    assert (await _reparse(sources, lineage)).recovered == 0


def test_rule_rerun_reparses_the_old_official_layout() -> None:
    assert "wayback_official" in reparse_sites(["official-legacy"], RULE_CHANGES)


def test_withdrawing_people_added_from_actor_pages_is_not_held() -> None:
    """(fork) 规则收紧后撤下只凭资料页补进来的人属于预期, 自动采用; 别人也少了的照旧留给人."""
    detail = {"actors": {"stored": ["架空花子", "架空月子", "架空星子"], "candidate": ["架空花子"]}}

    assert fewer_actors(detail, ["actors"], ["架空月子", "架空星子"]) is False
    assert fewer_actors(detail, ["actors"], ["架空月子"]) is True


def test_a_real_loss_is_held_while_a_page_added_person_stays() -> None:
    """(fork) 补进来的人重算后还在, 别人丢了: 补进来的人两边都不算, 照样扣下."""
    detail = {"actors": {"stored": ["架空花子", "架空月子", "架空星子"], "candidate": ["架空花子", "架空月子"]}}

    assert fewer_actors(detail, ["actors"], ["架空月子"]) is True


_WIKI = "https://seesaawiki.jp/w/sougouwiki/d/"
_SERIES_URL, _LISTED_URL = _WIKI + "series", _WIKI + "listed"


def _wiki_page(url: str, title: str, column: str, row: str, date: str) -> CapturedPage:
    body = (
        f"<html><head><title>{title} - 素人系総合 wiki</title></head><body><table><tr><th>NO</th><th>PHOTO</th>"
        f"<th>{column}</th><th>ACTRESS</th><th>RELEASE</th></tr><tr><td><a>TSTA-123</a></td><td></td><td>{row}</td>"
        f"<td><a>試験花子</a></td><td>{date}</td></tr></table></body></html>"
    )
    page = _page(url, "")
    return replace(page, body=body.encode("euc-jp"))


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("order", "release"),
    [
        (("series", "listed"), "2021-02-19"),
        (("listed", "series"), "2021-02-19"),
        (("series",), "2020-11-20"),  # 只有一页: 照这一页
    ],
)
async def test_series_and_works_pages_are_merged_like_the_fetch(
    sources: SourcesStore, lineage: LineageStore, order: tuple[str, ...], release: str
) -> None:
    pages = {
        "series": _wiki_page(_SERIES_URL, "試験クラブ", "SUBTITLE", "II", "2020-11-20"),
        "listed": _wiki_page(_LISTED_URL, "テストレーベル", "TITLE", "試験クラブII", "2021-02-19"),
    }
    old = {"number": "TSTA-123", "title": "旧", "actors": [{"name": "試験花子"}], "source_url": _SERIES_URL}
    await _record(sources, "sougouwiki_film", old, _SERIES_URL, [pages[name] for name in order])
    reparsed: dict[str, list[dict[str, Any]]] = {}
    await sources.current_movie_raw(1, "TSTA-123", reparsed=reparsed)
    assert reparsed == {}

    await _reparse(sources, lineage)

    [(_, payload, _)] = await _current(sources)
    assert (payload["release"], [a["name"] for a in payload["actors"]]) == (release, ["試験花子"])
    await sources.current_movie_raw(1, "TSTA-123", reparsed=reparsed)
    assert [page["title"] for page in reparsed["sougouwiki_film"]] == ["旧"]  # 被取代掉的旧内容
    multi = await sources.multi_page_movie_snapshots("sougouwiki_film")
    assert multi == ([(1, "TSTA-123")] if len(order) > 1 else [])


@pytest.mark.asyncio
async def test_reparsed_early_snapshot_without_film_id_is_matched_by_number(
    sources: SourcesStore, lineage: LineageStore, repo: Repository
) -> None:
    """早期快照没记影片编号: 番号只对应一部片时照样同步进主库."""
    old = {"number": "ZZZ-001", "title": "テスト作品", "actors": [{"name": "架空花子", "gender": "female"}]}
    film = await repo.upsert_metadata("ZZZ-001", actors=["架空花子"], raw={"r18dev:jp": old})
    assert film.id is not None
    detail = R18VideoDetail(
        video=R18Video(content_id="zzz00001", dvd_id="ZZZ-001", title_ja="テスト作品"),
        actresses=[R18Person(id=4242, name_kanji="架空花子")],
    )
    row = _page(
        "r18dev://zzz00001?lang=jp",
        json.dumps(detail.model_dump(mode="json"), ensure_ascii=False),
        origin_kind="db",
    )
    await sources.record_observations(
        subject_kind="movie",
        subject_key="ZZZ-001",
        observations=[SiteObservation(key="r18dev:jp", payload=old, detail_url="", fetched_at=STAMP, pages=[row])],
        metadata_id=None,
    )
    await reparse_movies(sources, lineage, sites=["r18dev"], metadata_ids=set(), numbers={"ZZZ-001"})

    changed = await sync_reparsed(repo, sources, [film.id])

    assert changed == 1
    [ids] = (await repo.list_actor_site_ids()).values()
    assert ids == {"r18dev": {"4242"}}
    assert await sync_reparsed(repo, sources, [film.id]) == 0


@pytest.mark.asyncio
async def test_syncing_one_film_does_not_look_up_unrelated_early_snapshots(
    sources: SourcesStore, lineage: LineageStore, repo: Repository, monkeypatch: pytest.MonkeyPatch
) -> None:
    films = []
    for i in range(5):
        number = f"ZZZ-00{i}"
        old = {"number": number, "title": "テスト作品", "actors": [{"name": "架空花子", "gender": "female"}]}
        film = await repo.upsert_metadata(number, actors=["架空花子"], raw={"r18dev:jp": old})
        assert film.id is not None
        films.append(film.id)
        detail = R18VideoDetail(
            video=R18Video(content_id=f"zzz0000{i}", dvd_id=number, title_ja="テスト作品"),
            actresses=[R18Person(id=4242 + i, name_kanji="架空花子")],
        )
        row = _page(
            f"r18dev://zzz0000{i}?lang=jp",
            json.dumps(detail.model_dump(mode="json"), ensure_ascii=False),
            origin_kind="db",
        )
        await sources.record_observations(
            subject_kind="movie",
            subject_key=number,
            observations=[SiteObservation(key="r18dev:jp", payload=old, detail_url="", fetched_at=STAMP, pages=[row])],
            metadata_id=None,
        )
    await reparse_movies(
        sources, lineage, sites=["r18dev"], metadata_ids=set(), numbers={f"ZZZ-00{i}" for i in range(5)}
    )
    looked_up: list[str] = []
    original = repo.list_metadata_by_number

    async def counted(number: str):
        looked_up.append(number)
        return await original(number)

    monkeypatch.setattr(repo, "list_metadata_by_number", counted)

    assert await sync_reparsed(repo, sources, [films[0]]) == 1
    assert looked_up == ["ZZZ-000"]


@pytest.mark.asyncio
async def test_earlier_reparses_are_backfilled_after_the_code_moved_on(
    sources: SourcesStore, lineage: LineageStore, repo: Repository, monkeypatch: pytest.MonkeyPatch
) -> None:
    """上一版解析出来没同步的早期快照, 换了代码版本 (同一页再解析判「没变化」) 照样补进主库, 只做一次."""
    old = {"number": "ZZZ-011", "title": "テスト作品", "actors": [{"name": "架空花子", "gender": "female"}]}
    film = await repo.upsert_metadata("ZZZ-011", actors=["架空花子"], raw={"r18dev:jp": old})
    assert film.id is not None
    detail = R18VideoDetail(
        video=R18Video(content_id="zzz00011", dvd_id="ZZZ-011", title_ja="テスト作品"),
        actresses=[R18Person(id=5151, name_kanji="架空花子")],
    )
    row = _page(
        "r18dev://zzz00011?lang=jp",
        json.dumps(detail.model_dump(mode="json"), ensure_ascii=False),
        origin_kind="db",
    )
    await sources.record_observations(
        subject_kind="movie",
        subject_key="ZZZ-011",
        observations=[SiteObservation(key="r18dev:jp", payload=old, detail_url="", fetched_at=STAMP, pages=[row])],
        metadata_id=None,
    )
    await reparse_movies(sources, lineage, sites=["r18dev"], metadata_ids=set(), numbers={"ZZZ-011"})
    monkeypatch.setattr("amane.sources.reparse.code_version", lambda: "next")
    await reparse_movies(sources, lineage, sites=["r18dev"], metadata_ids=set(), numbers={"ZZZ-011"})

    assert await sync_all_reparsed(repo, sources, lineage) == 1
    [ids] = (await repo.list_actor_site_ids()).values()
    assert ids == {"r18dev": {"5151"}}
    await repo.upsert_metadata("ZZZ-011", actors=["架空花子"], raw={"r18dev:jp": old})
    assert await sync_all_reparsed(repo, sources, lineage) == 0  # 做过就不再扫


class _FakeBatches:
    """按快照 id 分批读出的假来源库: 每批一行, 同一部片的两个站落在两批里 (Q493)."""

    def __init__(self, batches: list[list[tuple[int, int, str]]]) -> None:
        self.batches = batches

    async def connection(self) -> _FakeBatches:
        return self

    def execute(self, _query: str, _params: list[Any]) -> _FakeBatches:
        return self

    async def __aenter__(self) -> _FakeBatches:
        return self

    async def __aexit__(self, *_exc: object) -> None:
        return None

    async def fetchall(self) -> list[tuple[int, int, str]]:
        return self.batches.pop(0) if self.batches else []


@pytest.mark.asyncio
async def test_backfill_counts_a_film_once_across_batches(
    lineage: LineageStore, repo: Repository, monkeypatch: pytest.MonkeyPatch
) -> None:
    """一部片几个站的快照落在不同批、几批里都改了, 启动日志里也只算一部 (Q493)."""

    async def changed_every_batch(_repo: object, _conn: object, found: list[tuple[int, int]]) -> set[int]:
        return {film for _, film in found}

    monkeypatch.setattr("amane.sources.reparse_sync._apply", changed_every_batch)
    await lineage.connection()  # 第二层库没建过时直接返回 0, 不读来源库
    fake = _FakeBatches([[(1, 7, "ZZZ-001")], [(2, 7, "ZZZ-001")], [(3, 8, "ZZZ-002")]])

    assert await sync_all_reparsed(repo, fake, lineage) == 2  # type: ignore[arg-type]


@pytest.mark.asyncio
async def test_q493_count_is_films_not_batches(
    lineage: LineageStore, repo: Repository, monkeypatch: pytest.MonkeyPatch
) -> None:
    """(Q493) 同一部片在三批里都改了, 返回 1."""

    async def changed_every_batch(_repo: object, _conn: object, found: list[tuple[int, int]]) -> set[int]:
        return {film for _, film in found}

    monkeypatch.setattr("amane.sources.reparse_sync._apply", changed_every_batch)
    await lineage.connection()
    fake = _FakeBatches([[(1, 7, "ZZZ-001")], [(2, 7, "ZZZ-001")], [(3, 7, "ZZZ-001")]])

    assert await sync_all_reparsed(repo, fake, lineage) == 1  # type: ignore[arg-type]


def test_q521_previously_unsupported_sources_are_reparsed() -> None:
    """(Q521) 当时不在重新解析名单的九个来源, 和装后按登记重跑的名单."""
    added = {"dmm", "wayback_dmm", "javdb", "javlibrary", "javbus", "avbase", "deeps", "javdatabase", "jptt"}
    assert added <= set(SUPPORTED_SITES)
    rerun = set(MOVIE_RULES_REPARSE["part7a-reparse-gaps"]) | set(MOVIE_RULES_REPARSE["part7a-parsers"])
    # 之后才加的新来源 (如 avwikidb) 装前没有旧快照, 靠它自己的重抓登记补, 不进这两条重新解析名单
    refetched = {site for sites in MOVIE_RULES_REFETCH.values() for site in sites}
    assert set(SUPPORTED_SITES) - rerun <= refetched


@pytest.mark.asyncio
async def test_q521_backfilled_snapshot_finds_the_page_of_the_row_it_replaced(
    sources: SourcesStore, lineage: LineageStore
) -> None:
    """(Q521) 回填快照自己名下没有网页, 网页挂在被取代的旧行上: 照样能重新解析, 装后挑得到这部片."""
    await _record(sources, "hmv", _HMV_OLD, HMV_URL, [_page(HMV_URL, _hmv_page("DVD", "紹介。収録時間: 110分"))])
    await _record(sources, "hmv", {**_HMV_OLD, "title": "テスト作品 "}, HMV_URL, [])

    # 挑片函数是这次新加的: 有就核它挑得到; 重新解析本身走原有入口.
    if would_change := getattr(reparse, "films_reparse_would_change", None):
        assert await would_change(sources, ["hmv"], {1}) == {1}

    summary = await _reparse(sources, lineage)

    assert (summary.updated, summary.kept) == (1, 0)
