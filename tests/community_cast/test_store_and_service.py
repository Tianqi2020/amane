"""社区记载: 入库与历史、按番号刷新、艺名对照、wiki FC2 作品与演员页反查. 网络一律用假爬虫, 数据库用真 SQLite."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest.mock import AsyncMock

import pytest

from amane.community_cast.service import (
    DISCOVER_LIMIT,
    LINKED_ACTRESS_LIMIT,
    SITE,
    LinkedFilm,
    WikiFc2Works,
    discover_numbers,
    film_key,
    films_linked_to,
    is_due,
    linked_actresses,
    match_actresses,
    refresh_actress_works,
    refresh_film,
    wiki_fc2_works,
)
from amane.community_cast.store import CommunityCastStore, FilmCastRecord
from amane.crawlers.sites.fc2cmadb import (
    ActressWork,
    ActressWorksPage,
    CastState,
    CommunityActress,
    CommunityCast,
    FC2CMADBCrawler,
    WorksState,
)
from amane.db.models import Actor
from amane.db.repository import Repository
from amane.enums import ActorGender

URL = "https://fc2cmadb.com/articles/1401542"


def _a(actress_id: int, name: str, *aliases: str) -> CommunityActress:
    return CommunityActress(actress_id, name, tuple(aliases), f"https://fc2cmadb.com/actresses/{actress_id}")


@pytest.fixture
def store(tmp_path: Path) -> CommunityCastStore:
    return CommunityCastStore(tmp_path / "community-cast.db")


class TestStore:
    @pytest.mark.asyncio
    async def test_save_get_and_unchanged_content_keeps_history_empty(self, store: CommunityCastStore) -> None:
        first = await store.save("FC2-1401542", SITE, CastState.FOUND, URL, (_a(1, "噱头名", "艺名"),))
        got = await store.get("FC2-1401542", SITE)
        assert got is not None and got == first and got.actresses == (_a(1, "噱头名", "艺名"),)
        again = await store.save("FC2-1401542", SITE, CastState.FOUND, URL, (_a(1, "噱头名", "艺名"),))
        assert again.first_seen_at == first.first_seen_at
        assert await store.history("FC2-1401542", SITE) == []

    @pytest.mark.asyncio
    async def test_changed_content_moves_old_row_into_history(self, store: CommunityCastStore) -> None:
        old = await store.save("FC2-1", SITE, CastState.FOUND, URL, (_a(1, "甲"),))
        await store.save("FC2-1", SITE, CastState.FOUND, URL, (_a(1, "甲"), _a(2, "乙")))
        await store.save("FC2-1", SITE, CastState.NOT_FOUND, URL, ())
        history = await store.history("FC2-1", SITE)
        assert [(h.state, len(h.actresses)) for h in history] == [(CastState.FOUND, 1), (CastState.FOUND, 2)]
        assert history[0].first_seen_at == old.first_seen_at
        current = await store.get("FC2-1", SITE)
        assert current is not None and current.state is CastState.NOT_FOUND

    @pytest.mark.asyncio
    async def test_all_found_skips_empty_and_other_states(self, store: CommunityCastStore) -> None:
        await store.save("FC2-1", SITE, CastState.FOUND, URL, (_a(1, "甲"),))
        await store.save("FC2-2", SITE, CastState.FOUND, URL, ())
        await store.save("FC2-3", SITE, CastState.NOT_FOUND, URL, ())
        await store.save("FC2-4", "other", CastState.FOUND, URL, (_a(1, "甲"),))
        assert [r.number for r in await store.all_found(SITE)] == ["FC2-1"]

    @pytest.mark.parametrize("state", [CastState.NOT_LOGGED_IN, CastState.LOGIN_EXPIRED])
    @pytest.mark.asyncio
    async def test_local_states_are_refused(self, store: CommunityCastStore, state: CastState) -> None:
        with pytest.raises(ValueError, match="not stored"):
            await store.save("FC2-1", SITE, state, URL, ())

    @pytest.mark.asyncio
    async def test_missing_record(self, store: CommunityCastStore) -> None:
        assert await store.get("FC2-1", SITE) is None
        assert await store.all_found(SITE) == []


# (id, 番号, 期望)
_KEY_CASES: list[tuple[str, str, str | None]] = [
    ("库内写法", "FC2-1401542", "FC2-1401542"),
    ("官方写法", "FC2-PPV-1401542", "FC2-1401542"),
    ("小写连写", "fc2ppv1401542", "FC2-1401542"),
    ("有码番号", "SSIS-001", None),
    ("空串", "", None),
]


@pytest.mark.parametrize(("number", "expected"), [c[1:] for c in _KEY_CASES], ids=[c[0] for c in _KEY_CASES])
def test_film_key(number: str, expected: str | None) -> None:
    assert film_key(number) == expected


NOW = datetime(2026, 12, 18, tzinfo=UTC)


def _record(fetched_at: str) -> FilmCastRecord:
    return FilmCastRecord("FC2-1", SITE, CastState.FOUND, URL, (), fetched_at, fetched_at)


# (id, 记录, 是否到期)
_DUE_CASES: list[tuple[str, FilmCastRecord | None, bool]] = [
    ("没有记录", None, True),
    ("昨天取的", _record((NOW - timedelta(days=1)).isoformat()), False),
    ("差一秒满 30 天", _record((NOW - timedelta(days=30) + timedelta(seconds=1)).isoformat()), False),
    ("满 30 天", _record((NOW - timedelta(days=30)).isoformat()), True),
    ("时间坏了", _record("not-a-time"), True),
]


@pytest.mark.parametrize(("record", "due"), [c[1:] for c in _DUE_CASES], ids=[c[0] for c in _DUE_CASES])
def test_is_due(record: FilmCastRecord | None, due: bool) -> None:
    assert is_due(record, NOW) is due


def _crawler(cast: CommunityCast | None) -> tuple[FC2CMADBCrawler, AsyncMock]:
    crawler = AsyncMock(spec=FC2CMADBCrawler)
    crawler.community_actresses.return_value = cast
    return crawler, crawler.community_actresses


class TestRefresh:
    @pytest.mark.asyncio
    async def test_found_is_stored_under_library_number(self, store: CommunityCastStore) -> None:
        crawler, call = _crawler(CommunityCast(CastState.FOUND, URL, (_a(1, "甲"),)))
        outcome = await refresh_film(crawler, store, "FC2-PPV-1401542")
        call.assert_awaited_once_with("FC2-1401542")
        assert outcome is not None and outcome.attempt is CastState.FOUND
        assert outcome.record == await store.get("FC2-1401542", SITE)

    @pytest.mark.parametrize("state", [CastState.NOT_LOGGED_IN, CastState.LOGIN_EXPIRED])
    @pytest.mark.asyncio
    async def test_local_states_keep_the_old_record(self, store: CommunityCastStore, state: CastState) -> None:
        old = await store.save("FC2-1401542", SITE, CastState.FOUND, URL, (_a(1, "甲"),))
        crawler, _ = _crawler(CommunityCast(state, URL))
        outcome = await refresh_film(crawler, store, "FC2-1401542")
        assert outcome is not None and outcome.attempt is state and outcome.record == old

    @pytest.mark.asyncio
    async def test_not_fc2_sends_nothing(self, store: CommunityCastStore) -> None:
        crawler, call = _crawler(None)
        assert await refresh_film(crawler, store, "SSIS-001") is None
        call.assert_not_awaited()


async def _actor(repo: Repository, name: str, aliases: list[str], gender: ActorGender = ActorGender.FEMALE) -> int:
    async with repo._write_session() as session:
        actor = Actor(name=name, gender=gender)
        session.add(actor)
        await session.commit()
        await session.refresh(actor)
    await repo.save_actor(actor, aliases=aliases)
    assert actor.id is not None
    return actor.id


class TestMatch:
    @pytest.mark.asyncio
    async def test_alias_matching_library_actor_counts_as_stage_name(self, repo: Repository) -> None:
        stage = await _actor(repo, "神楽あまね", ["有栖川あまね"])
        views = await match_actresses(repo, [_a(1, "卖家噱头名", "有栖川あまね", "神楽あまね", "かぐらあまね")])
        (view,) = views
        # 一位演员只链一次 (先命中的写法), 噱头名与读音对不上库里任何人, 不链.
        assert [(m.written, m.actor_id) for m in view.matches] == [("有栖川あまね", stage)]
        assert view.ambiguous == ()

    @pytest.mark.asyncio
    async def test_same_name_different_people_is_not_linked(self, repo: Repository) -> None:
        await _actor(repo, "あい", ["ゆい"])
        await _actor(repo, "まい", ["ゆい"])
        (view,) = await match_actresses(repo, [_a(1, "ゆい")])
        assert view.matches == () and view.ambiguous == ("ゆい",)

    @pytest.mark.asyncio
    async def test_male_actor_is_never_linked(self, repo: Repository) -> None:
        await _actor(repo, "男優", [], ActorGender.MALE)
        (view,) = await match_actresses(repo, [_a(1, "男優")])
        assert view.matches == () and view.ambiguous == ()

    @pytest.mark.asyncio
    async def test_no_library_actor_and_empty_input(self, repo: Repository) -> None:
        (view,) = await match_actresses(repo, [_a(1, "誰でもない")])
        assert view.matches == () and view.ambiguous == ()
        assert await match_actresses(repo, []) == []


def _wiki(numbers: object, **extra: object) -> dict[str, object]:
    return {"sougouwiki": {"film_numbers": numbers, "source_url": "https://wiki/x", "fetched_at": "t", **extra}}


# (id, 演员 raw, 期望番号; None = 没有)
_WIKI_CASES: list[tuple[str, dict[str, object] | None, tuple[str, ...] | None]] = [
    ("只挑 FC2 并归一去重", _wiki(["SSIS-001", "FC2-PPV-111", "FC2-111", "FC2-222"]), ("FC2-111", "FC2-222")),
    ("没有 FC2", _wiki(["SSIS-001"]), None),
    ("作品不是列表", _wiki("FC2-111"), None),
    ("列表里混着非字符串", _wiki([None, 3, "FC2-111"]), ("FC2-111",)),
    ("快照带 _stale 不算", _wiki(["FC2-111"], _stale={"reason": "timeout"}), None),
    ("没有 wiki 快照", {"javdb": {"film_numbers": ["FC2-111"]}}, None),
    ("raw 为空", None, None),
]


@pytest.mark.parametrize(("raw", "expected"), [c[1:] for c in _WIKI_CASES], ids=[c[0] for c in _WIKI_CASES])
def test_wiki_fc2_works(raw: dict[str, object] | None, expected: tuple[str, ...] | None) -> None:
    got = wiki_fc2_works(raw)
    assert (got.numbers if got is not None else None) == expected
    if got is not None:
        assert (got.source_url, got.fetched_at) == ("https://wiki/x", "t")


def test_films_linked_to_uses_exact_names_and_one_entry_per_film() -> None:
    hit = FilmCastRecord("FC2-1", SITE, CastState.FOUND, URL, (_a(1, "噱头", "艺名"), _a(2, "艺名")), "t", "t")
    miss = FilmCastRecord("FC2-2", SITE, CastState.FOUND, URL, (_a(3, "艺名さん"),), "t", "t")
    linked = films_linked_to([hit, miss], ["艺名", ""])
    assert [(link.record.number, link.actress.actress_id, link.written) for link in linked] == [("FC2-1", 1, "艺名")]
    assert films_linked_to([hit], []) == []


def _w(video_id: int, release: str | None = "2026-01-01", *, removed: bool = False, title: str = "") -> ActressWork:
    return ActressWork(video_id, title or f"作品 {video_id}", release, 60, "卖家", False, removed)


def _page(page: int, *works: ActressWork, total: int = 31, last_page: int = 2) -> ActressWorksPage:
    actress = _a(6061, "演员甲", "演员乙")
    return ActressWorksPage(WorksState.FOUND, actress.url, page, actress, last_page, total, works)


class TestWorksStore:
    @pytest.mark.asyncio
    async def test_pages_accumulate_and_sort_newest_first(self, store: CommunityCastStore) -> None:
        await store.save_works(SITE, _page(2, _w(1, "2020-01-01"), _w(2, None)))
        record = await store.save_works(SITE, _page(1, _w(3, "2026-12-13"), _w(4, "2026-12-13"), _w(1, "2020-01-01")))
        assert record.pages == (1, 2) and (record.total, record.last_page) == (31, 2)
        assert [s.work.video_id for s in record.works] == [4, 3, 1, 2]
        assert record.actress == _a(6061, "演员甲", "演员乙")
        assert await store.works(SITE, 6061) == record

    @pytest.mark.asyncio
    async def test_changed_work_moves_old_row_into_history(self, store: CommunityCastStore) -> None:
        first = await store.save_works(SITE, _page(1, _w(1)))
        await store.save_works(SITE, _page(1, _w(1)))
        assert await store.work_history(SITE, 6061, 1) == []
        changed = await store.save_works(SITE, _page(1, _w(1, removed=True)))
        (history,) = await store.work_history(SITE, 6061, 1)
        assert history.work == _w(1) and history.first_seen_at == first.works[0].first_seen_at
        assert changed.works[0].work.removed

    @pytest.mark.parametrize(
        "page",
        [
            ActressWorksPage(WorksState.LOGIN_EXPIRED, "u", 1),
            ActressWorksPage(WorksState.NO_WORKS_FIELD, "u", 1, _a(1, "甲")),
            ActressWorksPage(WorksState.FOUND, "u", 1),
        ],
        ids=["登录过期", "没有作品栏", "缺演员"],
    )
    @pytest.mark.asyncio
    async def test_unstorable_pages_are_refused(self, store: CommunityCastStore, page: ActressWorksPage) -> None:
        with pytest.raises(ValueError, match="not stored"):
            await store.save_works(SITE, page)
        assert await store.works(SITE, 1) is None

    @pytest.mark.asyncio
    async def test_recorded_numbers_cover_every_state(self, store: CommunityCastStore) -> None:
        await store.save("FC2-1", SITE, CastState.FOUND, URL, ())
        await store.save("FC2-2", SITE, CastState.NOT_FOUND, URL, ())
        await store.save("FC2-3", "other", CastState.FOUND, URL, ())
        assert await store.recorded_numbers(SITE) == {"FC2-1", "FC2-2"}


class TestRefreshWorks:
    @pytest.mark.asyncio
    async def test_found_page_is_stored(self, store: CommunityCastStore) -> None:
        crawler = AsyncMock(spec=FC2CMADBCrawler)
        crawler.actress_works.return_value = _page(2, _w(9))
        outcome = await refresh_actress_works(crawler, store, 6061, 2)
        crawler.actress_works.assert_awaited_once_with(6061, 2)
        assert outcome.attempt is WorksState.FOUND
        assert outcome.record is not None and outcome.record.pages == (2,)

    @pytest.mark.parametrize("state", [WorksState.NOT_LOGGED_IN, WorksState.LOGIN_EXPIRED, WorksState.NOT_FOUND])
    @pytest.mark.asyncio
    async def test_other_states_keep_the_old_record(self, store: CommunityCastStore, state: WorksState) -> None:
        old = await store.save_works(SITE, _page(1, _w(1)))
        crawler = AsyncMock(spec=FC2CMADBCrawler)
        crawler.actress_works.return_value = ActressWorksPage(state, "u", 1)
        outcome = await refresh_actress_works(crawler, store, 6061, 1)
        assert outcome.attempt is state and outcome.record == old


def _link(actress: CommunityActress, number: str = "FC2-1") -> LinkedFilm:
    return LinkedFilm(FilmCastRecord(number, SITE, CastState.FOUND, URL, (actress,), "t", "t"), actress, actress.name)


def test_linked_actresses_dedupes_by_site_id_and_caps() -> None:
    links = [_link(_a(1, "甲")), _link(_a(2, "乙"), "FC2-2"), _link(_a(1, "甲"), "FC2-3")]
    assert [a.actress_id for a in linked_actresses(links)] == [1, 2]
    many = [_link(_a(i, f"名{i}"), f"FC2-{i}") for i in range(LINKED_ACTRESS_LIMIT + 2)]
    assert len(linked_actresses(many)) == LINKED_ACTRESS_LIMIT
    assert linked_actresses([]) == []


@pytest.mark.parametrize(
    ("numbers", "recorded", "expected_len", "first"),
    [
        (("FC2-1", "FC2-2"), {"FC2-1"}, 1, "FC2-2"),
        (tuple(f"FC2-{i}" for i in range(10)), set(), DISCOVER_LIMIT, "FC2-0"),
        (("FC2-1",), {"FC2-1"}, 0, None),
    ],
    ids=["跳过有记录的", "最多几部", "都查过"],
)
def test_discover_numbers(numbers: tuple[str, ...], recorded: set[str], expected_len: int, first: str | None) -> None:
    got = discover_numbers(WikiFc2Works(numbers, None, None), recorded)
    assert len(got) == expected_len and (got[0] if got else None) == first
    assert discover_numbers(None, recorded) == []
