"""(fork) MGSTAGE 版本 (文件实测时长只贴合 MGSTAGE 商品): 片名与导演先看 MGSTAGE、再片商官网, 发售日看 DMM / MGSTAGE."""

import pytest

from amane.aggregate.engine import aggregate, compile_priority
from amane.crawlers.models import FetchOptions, FileDuration, FilmActor, MediaMetadata, SearchQuery
from amane.enums import MetadataField, SiteName

_NUMBER = "ABW-100"


class _Site:
    def __init__(self, data: MediaMetadata) -> None:
        self.data = data

    async def fetch(self, query: SearchQuery, options: FetchOptions | None = None) -> MediaMetadata | None:
        return self.data


def _page(title: str, runtime: int, release: str, *, directors: list[str] | None = None) -> MediaMetadata:
    return MediaMetadata(
        number=_NUMBER,
        title=title,
        runtime=runtime,
        release=release,
        release_physical=release,
        actors=[FilmActor(name="丙山花子")],
        directors=directors or [],
    )


async def _run(pages: dict[str, MediaMetadata], minutes: float | None, route: list[SiteName]):
    priority = compile_priority(route, {f: [SiteName.DMM] for f in (MetadataField.TITLE, MetadataField.DIRECTORS)})
    query = SearchQuery(_NUMBER, file_duration=FileDuration(minutes * 60, 3, 3) if minutes else None)
    result = await aggregate(query, {site: _Site(data) for site, data in pages.items()}, priority)
    return result.metadata, {str(k): str(v).split(":")[0] for k, v in result.field_sources.items()}


_ROUTE = [SiteName.OFFICIAL, SiteName.PRESTIGE, SiteName.DMM, SiteName.MGSTAGE]


def _pages(mgs_runtime: int = 120) -> dict[str, MediaMetadata]:
    return {
        "dmm": _page("作品の題名です DMM", 120, "2020-01-10", directors=["甲野太郎"]),
        "mgstage": _page("作品の題名です MGS", mgs_runtime, "2020-01-10"),
        "prestige": _page("作品の題名です 官方", 120, "2020-01-10", directors=["乙川次郎"]),
    }


@pytest.mark.asyncio
async def test_mgstage_version_takes_title_from_mgstage_and_director_from_the_studio_site() -> None:
    meta, sources = await _run(_pages(mgs_runtime=145), 145, _ROUTE)
    assert sources["title"] == "mgstage"
    assert sources["directors"] == "prestige"  # MGSTAGE 没有导演栏
    assert meta.directors == ["乙川次郎"]


@pytest.mark.asyncio
async def test_without_studio_director_the_original_order_stays() -> None:
    pages = _pages(mgs_runtime=145)
    pages["prestige"] = _page("作品の題名です 官方", 120, "2020-01-10")
    _, sources = await _run(pages, 145, _ROUTE)
    assert sources["directors"] == "dmm"


@pytest.mark.asyncio
@pytest.mark.parametrize("minutes", [120, None])
async def test_not_the_mgstage_version_keeps_dmm_first(minutes: float | None) -> None:
    """两边片长都对得上或不知道文件时长: 不认 MGSTAGE 版本."""
    _, sources = await _run(_pages(), minutes, _ROUTE)
    assert sources["title"] == "dmm"
    assert sources["directors"] == "dmm"


@pytest.mark.asyncio
async def test_mgstage_version_release_date_comes_from_dmm_or_mgstage() -> None:
    pages = _pages(mgs_runtime=145)
    pages["prestige"] = _page("作品の題名です 官方", 120, "2020-03-01")
    meta, sources = await _run(pages, 145, _ROUTE)
    assert meta.release == "2020-01-10"
    assert sources["release"] in {"dmm", "mgstage"}
