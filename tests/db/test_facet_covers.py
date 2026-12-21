"""(fork) 分类海报模式的代表影片: 每个分类取有海报、发行日最晚的一部."""

from __future__ import annotations

from typing import TYPE_CHECKING

import pytest

from amane.db.models import FacetKind

if TYPE_CHECKING:
    from amane.db.repository import Repository


async def _facet_id(repo: Repository, kind: FacetKind, name: str) -> int:
    items, _total = await repo.list_facets(kind, search=name, limit=50)
    return next(item.id for item in items if item.name == name)


async def _upsert(repo: Repository, kind: FacetKind, number: str, release: str | None, posters: list[str]) -> None:
    """影片挂到名为「系列甲」的 kind 分类上."""
    if kind is FacetKind.SERIES:
        await repo.upsert_metadata(number=number, release=release, poster_urls=posters, series="系列甲")
    elif kind is FacetKind.STUDIO:
        await repo.upsert_metadata(number=number, release=release, poster_urls=posters, studio="系列甲")
    elif kind is FacetKind.PUBLISHER:
        await repo.upsert_metadata(number=number, release=release, poster_urls=posters, publisher="系列甲")
    elif kind is FacetKind.TAG:
        await repo.upsert_metadata(number=number, release=release, poster_urls=posters, tags=["系列甲"])
    else:
        await repo.upsert_metadata(number=number, release=release, poster_urls=posters, directors=["系列甲"])


# (番号, 发行日, 有没有海报); 都挂在同一个分类上.
type Film = tuple[str, str | None, bool]


@pytest.mark.parametrize(
    ("films", "expected"),
    [
        pytest.param([("AAA-001", "2020-01-01", True), ("AAA-002", "2021-05-01", True)], "AAA-002", id="newest"),
        pytest.param(
            [("AAA-001", "2020-01-01", True), ("AAA-002", "2021-05-01", False)], "AAA-001", id="newest-has-no-poster"
        ),
        pytest.param([("AAA-001", None, True), ("AAA-002", "2019-03-03", True)], "AAA-002", id="no-release-last"),
        pytest.param([("AAA-001", "", True), ("AAA-002", "2019-03-03", True)], "AAA-002", id="empty-release-last"),
        pytest.param(
            [("AAA-001", "2020-01-01", True), ("AAA-002", "2020-01-01", True)], "AAA-002", id="same-day-later-id"
        ),
        pytest.param([("AAA-001", "2020-01-01", False)], None, id="no-poster-at-all"),
    ],
)
@pytest.mark.parametrize(
    "kind",
    [FacetKind.SERIES, FacetKind.STUDIO, FacetKind.PUBLISHER, FacetKind.TAG, FacetKind.DIRECTOR],
)
@pytest.mark.asyncio(loop_scope="function")
async def test_cover_is_newest_film_with_a_poster(
    repo: Repository, kind: FacetKind, films: list[Film], expected: str | None
) -> None:
    for number, release, poster in films:
        await _upsert(repo, kind, number, release, [f"https://img.example/{number}.jpg"] if poster else [])
    facet_id = await _facet_id(repo, kind, "系列甲")

    covers = await repo.facet_covers(kind, [facet_id])

    if expected is None:
        assert covers == {}
        return
    cover = covers[facet_id]
    assert cover.number == expected
    assert cover.poster_url == f"https://img.example/{expected}.jpg"


@pytest.mark.asyncio(loop_scope="function")
async def test_user_tag_and_unrelated_facets(repo: Repository) -> None:
    tagged = await repo.upsert_metadata(number="BBB-001", series="系列甲", poster_urls=["https://img.example/b1.jpg"])
    other = await repo.upsert_metadata(
        number="BBB-002", series="系列乙", release="2030-01-01", poster_urls=["https://img.example/b2.jpg"]
    )
    assert tagged.id is not None and other.id is not None
    (tag,), _created = await repo.ensure_user_tags(["想看"])
    assert tag.id is not None
    await repo.apply_metadata_user_tags([tagged.id], [tag.id], action="attach")
    first = await _facet_id(repo, FacetKind.SERIES, "系列甲")
    second = await _facet_id(repo, FacetKind.SERIES, "系列乙")

    user_tag_covers = await repo.facet_covers(FacetKind.USER_TAG, [tag.id])
    series_covers = await repo.facet_covers(FacetKind.SERIES, [first, second, 999_999])

    # 新片只属于别的系列, 不串到这个系列上; 不存在的 id 不出现
    assert user_tag_covers[tag.id].metadata_id == tagged.id
    assert {k: v.number for k, v in series_covers.items()} == {first: "BBB-001", second: "BBB-002"}
    assert await repo.facet_covers(FacetKind.SERIES, []) == {}
