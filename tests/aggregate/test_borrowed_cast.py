"""(fork) Q338 / Q340: 本体各站都没有演员时, 借同一作品别的版次或总集编收录原片的, 写明出处. 名字全是编的."""

import inspect
from typing import Any

import pytest

from amane.aggregate import aggregate, compile_priority
from amane.crawlers.models import FilmActor, MediaMetadata, SearchQuery
from amane.crawlers.r18dev.mapper import to_metadata
from amane.crawlers.r18dev.models import R18Person, R18VideoDetail
from amane.crawlers.r18dev.repository import R18Repository
from amane.enums import ActorGender


class _Crawler:
    def __init__(self, **fields: Any) -> None:
        self._fields = fields

    async def fetch(self, query: SearchQuery, options: object = None) -> MediaMetadata:
        return MediaMetadata(**{"number": "X-1", "title": "作品の題名", **self._fields})


def _women(*names: str) -> list[FilmActor]:
    return [FilmActor(name=n, gender=ActorGender.FEMALE) for n in names]


def _edition(*names: str) -> dict[str, Any]:
    return {"edition_cast": _women(*names), "edition_cast_from": "1x00001ai"}


async def _run(
    source_cast: list[tuple[str, list[str]]] | None = None, approved: tuple[str, ...] = (), **sites: dict[str, Any]
):
    crawlers = {site: _Crawler(**fields) for site, fields in sites.items()}
    extra: dict[str, Any] = {"approved_costars": approved}
    # 借原片是新参数: 修前没有, 照旧调用, 让断言说话
    if source_cast is not None and "load_source_cast" in inspect.signature(aggregate).parameters:

        async def load() -> list[tuple[str, list[str]]]:
            return source_cast

        extra["load_source_cast"] = load
    return await aggregate(SearchQuery("X-1"), crawlers, compile_priority(list(sites), {}), **extra)


def _names(result: Any) -> list[str]:
    return [a.name for a in result.metadata.actors]


@pytest.mark.asyncio
async def test_q338_cast_of_another_edition_is_borrowed_with_its_origin() -> None:
    result = await _run(r18dev=_edition("青空一花", "海野二葉"), javbus={})
    assert _names(result) == ["青空一花", "海野二葉"]
    assert result.field_sources["actors"] == "r18dev:edition=1x00001ai"
    assert result.metadata.item_sources["actors"]["海野二葉"] == "r18dev:edition=1x00001ai"


@pytest.mark.asyncio
async def test_q338_own_cast_wins_over_another_edition() -> None:
    result = await _run(r18dev=_edition("青空一花", "海野二葉"), javbus={"actors": _women("山川三奈")})
    assert _names(result) == ["山川三奈"]


@pytest.mark.asyncio
async def test_q338_old_nfo_cast_does_not_block_borrowing() -> None:
    result = await _run(r18dev=_edition("青空一花"), local_nfo={"actors": _women("山川三奈")})
    assert _names(result) == ["青空一花"]


@pytest.mark.asyncio
async def test_q338_borrowed_cast_passes_the_headcount_and_name_checks() -> None:
    too_many = await _run(r18dev={"title": "美女2名の共演", **_edition("青空一花", "海野二葉", "山川三奈")})
    assert _names(too_many) == []
    stand_ins = await _run(r18dev=_edition("素人さん", "青空一花"))
    assert _names(stand_ins) == ["青空一花"]


def test_q338_r18_row_keeps_the_edition_cast_apart_from_the_films_own() -> None:
    detail = R18VideoDetail.model_validate(
        {
            "video": {"content_id": "x00001"},
            "edition_cast": [{"id": 5, "name_kanji": "青空一花"}],
            "edition_cast_cid": "1x00001ai",
        }
    )
    got = to_metadata(detail, "X-1").model_dump()
    assert got["actors"] == []
    assert [a["name"] for a in got.get("edition_cast", [])] == ["青空一花"]
    assert got.get("edition_cast_from") == "1x00001ai"


@pytest.mark.asyncio
async def test_q340_cast_of_the_included_films_is_borrowed_with_its_origin() -> None:
    result = await _run([("ABC-001", ["青空一花"]), ("ABC-002", ["海野二葉"]), ("ABC-003", ["青空一花"])], javbus={})
    assert _names(result) == ["青空一花", "海野二葉"]
    assert result.metadata.item_sources["actors"] == {
        "青空一花": "compilation:ABC-001",
        "海野二葉": "compilation:ABC-002",
    }
    evidence = result.cast_evidence["青空一花"]
    assert [item.site for item in evidence.listings] == ["compilation:ABC-001", "compilation:ABC-003"]


@pytest.mark.asyncio
async def test_q340_nothing_to_borrow_leaves_the_cast_empty_and_own_cast_wins() -> None:
    assert _names(await _run([], javbus={})) == []
    own = await _run([("ABC-001", ["青空一花"])], javbus={"actors": _women("山川三奈")})
    assert _names(own) == ["山川三奈"]


@pytest.mark.asyncio
async def test_q340_cast_of_a_film_with_several_actresses_is_only_held_for_review() -> None:
    result = await _run([("ABC-001", ["青空一花"]), ("ABC-002", ["海野二葉", "山川三奈"])], javbus={})
    assert _names(result) == ["青空一花"]
    held = {e["name"]: e for e in result.costars if e["status"] == "pending"}
    assert set(held) == {"海野二葉", "山川三奈"}
    assert held["海野二葉"]["sources"] == ["compilation:ABC-002"]


@pytest.mark.asyncio
async def test_q340_adopted_candidate_is_added_on_the_next_scrape() -> None:
    films = [("ABC-002", ["海野二葉", "山川三奈"])]
    result = await _run(films, approved=("海野二葉",), javbus={})
    assert _names(result) == ["海野二葉"]
    assert result.metadata.item_sources["actors"]["海野二葉"] == "compilation:ABC-002"
    status = {e["name"]: e["status"] for e in result.costars}
    assert status == {"海野二葉": "adopted", "山川三奈": "pending"}


class _Nested:
    async def __aenter__(self) -> None: ...

    async def __aexit__(self, *_: object) -> None: ...


@pytest.mark.asyncio
async def test_q338_repository_borrows_only_when_the_scraper_asks() -> None:
    class _Rows:
        def mappings(self) -> _Rows:
            return self

        def all(self) -> list[dict]:
            return []

    class _Session:
        def begin_nested(self) -> _Nested:
            return _Nested()

        async def execute(self, *_: object) -> _Rows:
            return _Rows()

    class _Repo(R18Repository):
        async def find_edition_rows(self, number: str, **_: object) -> list[dict]:
            return [{"content_id": "x00001"}, {"content_id": "x00001v"}]

        async def _actresses(self, content_id: str) -> list[R18Person]:
            return [R18Person(id=5, name_kanji="青空一花")] if content_id == "x00001v" else []

        async def _build_detail(self, *_: object) -> R18VideoDetail:
            return R18VideoDetail.model_validate({"video": {"content_id": "x00001"}})

    row = {"content_id": "x00001", "maker_id": 1}
    for asked, expected in ((False, None), (True, "x00001v")):
        repo = _Repo(_Session())  # type: ignore[arg-type]
        if asked:
            repo.borrow_edition_cast = True
        detail = await repo._finish_detail("X-1", row, None, None, None)
        assert getattr(detail, "edition_cast_cid", None) == expected
