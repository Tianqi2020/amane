"""降级站 (同作品、不同商品: 片长与文件差很远) 的图片与预告只在别的站都没有值时才兜底, 并且引擎逐项记下每个地址来自哪个站."""

from collections import defaultdict

import pytest

from amane.aggregate import aggregate
from amane.aggregate.identity import FileWitness
from amane.crawlers.models import MediaMetadata, SearchQuery
from tests.aggregate.moon_data import NUMBER, file_duration
from tests.aggregate.test_engine import MockCrawler

DMM, R18, BUS = "dmm", "r18dev", "javbus"


def _film(runtime: int, site: str, *, trailer: bool = True, images: bool = True) -> MediaMetadata:
    update: dict = {}
    if images:
        update = {"poster_urls": [f"http://{site}/p.jpg"], "thumb_urls": [f"http://{site}/t.jpg"]}
        if trailer:
            update["trailer_urls"] = [f"http://{site}/v.mp4"]
    return MediaMetadata.model_validate(
        {
            "number": NUMBER,
            "title": "制服女子たちの放課後",
            "actors": ["甲", "乙"],
            "release": "2020-01-01",
            "runtime": runtime,
            **update,
        }
    )


async def _run(data: dict[str, MediaMetadata], order: list[str]):
    witness = FileWitness(view=None, file_duration=file_duration(117))
    return await aggregate(
        SearchQuery(NUMBER),
        {site: MockCrawler(meta) for site, meta in data.items()},
        defaultdict(lambda: list(order)),
        witness=witness,
    )


@pytest.mark.asyncio
async def test_demoted_site_images_and_trailer_are_not_used_when_others_have_them() -> None:
    result = await _run({DMM: _film(49, DMM), R18: _film(115, R18), BUS: _film(117, BUS)}, [DMM, R18, BUS])
    assert {item["site"] for item in result.demoted_sources} == {DMM}
    meta = result.metadata
    assert not any("dmm" in u for u in [*meta.poster_urls, *meta.thumb_urls, *meta.trailer_urls])
    assert meta.poster_urls == ["http://r18dev/p.jpg", "http://javbus/p.jpg"]
    # 引擎逐项记下来源 (第二层直接用).
    assert meta.item_sources["poster_urls"] == {"http://r18dev/p.jpg": R18, "http://javbus/p.jpg": BUS}
    assert meta.item_sources["trailer_urls"]["http://javbus/v.mp4"] == BUS


@pytest.mark.asyncio
async def test_demoted_site_is_the_last_resort_per_field() -> None:
    """别的站没有预告时, 预告兜底用降级站的; 有图的字段仍不取它."""
    result = await _run(
        {DMM: _film(49, DMM), R18: _film(115, R18, trailer=False), BUS: _film(117, BUS, trailer=False)},
        [DMM, R18, BUS],
    )
    meta = result.metadata
    assert meta.trailer_urls == ["http://dmm/v.mp4"] and meta.item_sources["trailer_urls"] == {"http://dmm/v.mp4": DMM}
    assert not any("dmm" in u for u in [*meta.poster_urls, *meta.thumb_urls])


@pytest.mark.asyncio
async def test_only_demoted_site_has_images_then_it_is_used() -> None:
    result = await _run(
        {DMM: _film(49, DMM), R18: _film(115, R18, images=False), BUS: _film(117, BUS, images=False)},
        [DMM, R18, BUS],
    )
    assert result.metadata.poster_urls == ["http://dmm/p.jpg"]
    assert result.metadata.item_sources["poster_urls"] == {"http://dmm/p.jpg": DMM}


@pytest.mark.asyncio
async def test_poster_is_left_empty_for_cropping_when_others_have_a_cover() -> None:
    """别的站有封面、没有海报: 海报留空 (物化时从封面裁切), 不拿降级站 (另一个商品) 的海报兜底; 封面本身仍不取降级站的."""

    def cover_only(runtime: int, site: str) -> MediaMetadata:
        return _film(runtime, site).model_copy(update={"poster_urls": []})

    result = await _run({DMM: _film(49, DMM), R18: cover_only(115, R18), BUS: cover_only(117, BUS)}, [DMM, R18, BUS])
    meta = result.metadata
    assert meta.poster_urls == [] and meta.thumb_urls == ["http://r18dev/t.jpg", "http://javbus/t.jpg"]
    # 降级站的海报留作物化的最后候选 (带来源站), 但不进 item_sources: 真用上了才由刮削记入.
    assert meta.poster_fallback == {"http://dmm/p.jpg": DMM}
    assert meta.item_sources["poster_urls"] == {}


@pytest.mark.asyncio
async def test_poster_falls_back_to_demoted_site_only_when_no_cover_anywhere_else() -> None:
    """别的站海报和封面都没有: 才轮到降级站的海报."""

    def bare(runtime: int) -> MediaMetadata:
        return _film(runtime, "x", images=False)

    result = await _run({DMM: _film(49, DMM), R18: bare(115), BUS: bare(117)}, [DMM, R18, BUS])
    assert result.metadata.poster_urls == ["http://dmm/p.jpg"]


@pytest.mark.asyncio
async def test_trailers_are_ordered_by_quality_across_sites() -> None:
    """(fork) 字段链靠前的站给的是低档时, 后面站的高档排到前面; 看不出档位的排在低档小样前面."""

    def with_trailer(url: str, site: str) -> MediaMetadata:
        return _film(117, site).model_copy(update={"trailer_urls": [url]})

    low, plain, high = "http://dmm/abc00001_sm_w.mp4", "http://javbus/v.mp4", "http://r18dev/abc00001_mhb_w.mp4"
    result = await _run(
        {DMM: with_trailer(low, DMM), BUS: with_trailer(plain, BUS), R18: with_trailer(high, R18)}, [DMM, BUS, R18]
    )
    assert result.metadata.trailer_urls == [high, plain, low]
    assert result.metadata.item_sources["trailer_urls"][high] == R18
