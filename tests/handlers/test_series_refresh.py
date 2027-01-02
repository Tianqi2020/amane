"""SERIES_REFRESH: 解析本地系列的 DMM 系列 ID (快照 → r18 → DMM), 再把系列作品合并进清单. 来源用替身, 不联网."""

import asyncio
from collections.abc import Mapping
from typing import Any
from unittest.mock import AsyncMock

import pytest
import structlog
from pydantic import ValidationError

from amane.config.manager import SeriesCatalogConfig, SeriesImageDownload, SeriesImageInterval
from amane.crawlers.factory import CrawlerFactory
from amane.crawlers.models import SeriesRef, SeriesWork
from amane.crawlers.series import SeriesCatalogSource, SeriesLookupError
from amane.db.models import FacetKind, SeriesWorkStatus
from amane.db.repository import Repository
from amane.handlers import SeriesRefreshHandler, SeriesRefreshPayload
from amane.handlers.series_refresh import image_pause
from amane.net.errors import FailureReason, SourceError

DIGITAL_URL = "https://video.dmm.co.jp/av/content/?id=ymdd00454"
MONO_URL = "https://www.dmm.co.jp/mono/dvd/-/detail/=/cid=1ymdd454/"


def _source() -> AsyncMock:
    source = AsyncMock(spec=SeriesCatalogSource)
    source.r18_series.return_value = None
    source.dmm_series.return_value = None
    source.dmm_mono_series.return_value = None
    source.r18_maker_series.return_value = []
    source.work_traits.return_value = None  # 没配 r18 镜像: 分类只按标题规则
    source.list_works.return_value = [SeriesWork(number="A-1"), SeriesWork(number="A-2")]
    return source


def _handler(repo: Repository, source: AsyncMock) -> SeriesRefreshHandler:
    factory = AsyncMock(spec=CrawlerFactory)
    factory.get_series_source.return_value = source
    return SeriesRefreshHandler(repo, factory)


async def _series_id(repo: Repository, name: str) -> int:
    return next(ref.id for ref in await repo.list_series_without_catalog() if ref.name == name)


@pytest.mark.asyncio(loop_scope="function")
@pytest.mark.parametrize(
    ("film", "r18", "expected_id", "r18_called", "dmm_calls"),
    [
        pytest.param(
            {"raw": {"dmm": {"series_id": "111", "series": "系列甲"}}},
            SeriesRef(id="999"),
            "111",
            False,
            0,
            id="raw-snapshot",
        ),
        pytest.param(
            {"raw": {"r18dev": {"series_id": "222", "series": "系列甲"}}}, None, "222", False, 0, id="raw-r18dev"
        ),
        # r18dev 的快照按语言分开存; 番号在镜像里查到的可能是同番号的另一部片.
        pytest.param(
            {"raw": {"dmm": {"series": "系列甲"}, "r18dev:jp": {"series_id": "222", "series": "系列甲"}}},
            SeriesRef(id="999"),
            "222",
            False,
            0,
            id="raw-r18dev-by-language",
        ),
        pytest.param({"raw": {"dmm": {"series_id": ""}}}, SeriesRef(id="333", name="r18 名"), "333", True, 0, id="r18"),
        pytest.param({"source_urls": {"dmm": DIGITAL_URL}}, None, "444", True, 1, id="dmm-digital-url"),
        # 快照给的系列名与库里的不是同一个: 它的 ID 是别的系列的, 不取.
        pytest.param(
            {"raw": {"dmm": {"series_id": "555", "series": "别的系列"}}},
            SeriesRef(id="333", name="r18 名"),
            "333",
            True,
            0,
            id="other-series-name",
        ),
        # DMM 的系列名被打码 (和谐), 库里存的是还原后的写法: 仍是同一个系列, 取它的 ID.
        pytest.param(
            {"raw": {"dmm": {"series_id": "777", "series": "系列●"}}}, None, "777", False, 0, id="masked-snapshot-name"
        ),
        # 打码位数与库里的写法对不上: 不是同一个系列名.
        pytest.param(
            {"raw": {"dmm": {"series_id": "888", "series": "系列●●"}}},
            SeriesRef(id="333", name="r18 名"),
            "333",
            True,
            0,
            id="masked-name-length-differs",
        ),
        # 被排除的站的快照不供系列 ID.
        pytest.param(
            {"raw": {"dmm": {"series_id": "666", "series": "系列甲", "_identity": {"state": "excluded", "at": "t"}}}},
            SeriesRef(id="333", name="r18 名"),
            "333",
            True,
            0,
            id="excluded-site",
        ),
    ],
)
async def test_resolution_order(
    repo: Repository, film: dict, r18: SeriesRef | None, expected_id: str, r18_called: bool, dmm_calls: int
) -> None:
    """先看快照里记的 ID, 再查 r18 (不联网), 最后才联网问 DMM; 前一步命中就不做后面的."""
    await repo.upsert_metadata("YMDD-454", series="系列甲", **film)
    source = _source()
    source.r18_series.return_value = r18
    source.dmm_series.return_value = SeriesRef(id="444", name="DMM 名")

    result = await _handler(repo, source).handle(SeriesRefreshPayload())

    assert result.success and result.result is not None
    assert (result.result.resolved, result.result.unresolved) == (1, 0)
    assert source.r18_series.await_count == (1 if r18_called else 0)
    assert source.dmm_series.await_count == dmm_calls
    catalog_ids = await repo.list_series_catalog_ids()
    assert len(catalog_ids) == 1
    catalog = await repo.get_series_catalog(catalog_ids[0])
    assert catalog is not None
    assert catalog.dmm_series_id == expected_id
    source.list_works.assert_awaited_once_with(expected_id)


MONO_THUMB = "https://pics.dmm.co.jp/mono/movie/adult/ymdd454so/ymdd454sopl.jpg"


@pytest.mark.asyncio(loop_scope="function")
@pytest.mark.parametrize(
    ("series", "film", "found_cid", "asked"),
    [
        # 配信与通販合并的快照只留配信链接: 从封面图所在的通販商品目录取 cid; 图片目录多了后缀, 商品页是去掉后缀的.
        pytest.param(
            "系列甲",
            {
                "source_urls": {"dmm": DIGITAL_URL},
                "raw": {"dmm": {"series": "系列甲", "thumb_urls": [DIGITAL_URL, MONO_THUMB]}},
            },
            "ymdd454",
            ["ymdd454so", "ymdd454"],
            id="mono-thumb-suffix",
        ),
        # 只有通販页: 先取来源链接里的 cid.
        pytest.param(
            "系列甲",
            {"source_urls": {"dmm": MONO_URL}, "raw": {"dmm": {"series": "系列甲", "thumb_urls": [MONO_THUMB]}}},
            "1ymdd454",
            ["1ymdd454"],
            id="mono-url",
        ),
        # DMM 的系列名被打码 (和谐), 库里是还原后的写法: 仍去通販页取.
        pytest.param(
            "系列レイプ甲",
            {"raw": {"dmm": {"series": "系列レ●プ甲", "thumb_urls": [MONO_THUMB]}}},
            "ymdd454so",
            ["ymdd454so"],
            id="masked-dmm-name",
        ),
        # 打码位数对不上: 不是同一个系列名, 不联网.
        pytest.param(
            "系列レイプ甲",
            {"raw": {"dmm": {"series": "系列レ●●プ甲", "thumb_urls": [MONO_THUMB]}}},
            None,
            [],
            id="masked-length-differs",
        ),
        # 系列名不是 DMM 给的 (别的站): 通販页上也不会有, 不联网.
        pytest.param(
            "系列甲",
            {"source_urls": {"dmm": MONO_URL}, "raw": {"dmm": {"series": "别的系列"}, "javbus": {"series": "系列甲"}}},
            None,
            [],
            id="named-by-other-site",
        ),
        # 快照没有通販商品的线索: 不联网.
        pytest.param(
            "系列甲", {"raw": {"dmm": {"series": "系列甲", "thumb_urls": [DIGITAL_URL]}}}, None, [], id="no-mono-clue"
        ),
    ],
)
async def test_mono_series_lookup_when_digital_has_none(
    repo: Repository, series: str, film: dict, found_cid: str | None, asked: list[str]
) -> None:
    """(fork) 配信柜台没把作品挂进系列、系列名来自通販页时, 系列 ID 从通販商品页取."""
    await repo.upsert_metadata("YMDD-454", series=series, **film)
    source = _source()

    async def mono_series(cid: str) -> SeriesRef | None:
        return SeriesRef(id="4600001", name=series) if cid == found_cid else None

    source.dmm_mono_series.side_effect = mono_series

    result = await _handler(repo, source).handle(SeriesRefreshPayload())

    assert result.result is not None
    assert [call.args[0] for call in source.dmm_mono_series.await_args_list] == asked
    if found_cid is None:
        assert result.result.unresolved == 1
        return
    assert result.result.resolved == 1
    (catalog_id,) = await repo.list_series_catalog_ids()
    catalog = await repo.get_series_catalog(catalog_id)
    assert catalog is not None and catalog.dmm_series_id == "4600001"


@pytest.mark.asyncio(loop_scope="function")
async def test_mono_series_lookup_is_capped(repo: Repository) -> None:
    """通販页每个系列至多看 4 次 (候选按影片顺序, 同一编号只看一次)."""
    for i in range(4):
        thumb = f"https://pics.dmm.co.jp/mono/movie/adult/aaa{i}so/aaa{i}sopl.jpg"
        await repo.upsert_metadata(
            f"AAA-{i:03d}", series="系列甲", raw={"dmm": {"series": "系列甲", "thumb_urls": [thumb]}}
        )
    source = _source()

    result = await _handler(repo, source).handle(SeriesRefreshPayload())

    assert result.result is not None and result.result.unresolved == 1
    assert source.dmm_mono_series.await_count == 4


@pytest.mark.asyncio(loop_scope="function")
async def test_dmm_lookup_skips_retail_urls_and_is_capped(repo: Repository) -> None:
    for i in range(5):
        await repo.upsert_metadata(
            f"AAA-{i:03d}", series="系列甲", source_urls={"dmm": DIGITAL_URL.replace("454", str(i))}
        )
    await repo.upsert_metadata("ZZZ-001", series="系列乙", source_urls={"dmm": MONO_URL})
    source = _source()

    result = await _handler(repo, source).handle(SeriesRefreshPayload())

    assert result.result is not None and result.result.unresolved == 2
    # 系列甲最多联网 3 次; 系列乙只有通販链接, 不联网.
    assert source.dmm_series.await_count == 3


@pytest.mark.asyncio(loop_scope="function")
async def test_unresolved_keeps_reason_and_is_retried_next_time(repo: Repository) -> None:
    await repo.upsert_metadata("AAA-001", series="系列甲")
    source = _source()
    handler = _handler(repo, source)

    result = await handler.handle(SeriesRefreshPayload())
    assert result.success and result.result is not None
    assert (result.result.resolved, result.result.unresolved, result.result.refreshed) == (0, 1, 0)
    series_id = await _series_id(repo, "系列甲")
    reason = await repo.get_series_link_error(series_id)
    assert reason is not None and "AAA-001" in reason

    source.r18_series.return_value = SeriesRef(id="5", name="系列甲")
    result = await handler.handle(SeriesRefreshPayload())
    assert result.result is not None and result.result.resolved == 1
    assert await repo.get_series_link_error(series_id) is None


@pytest.mark.asyncio(loop_scope="function")
@pytest.mark.parametrize(
    ("listed", "expected"),
    [
        pytest.param([("7", "系列強制")], "7", id="same-name"),
        # DMM 的系列名被打码 (和谐)
        pytest.param([("7", "系列●制"), ("8", "別の系列")], "7", id="masked-name"),
        pytest.param([("7", "系列強制"), ("7", "系列●制")], "7", id="same-series-twice"),
        pytest.param([("7", "系列●制"), ("8", "系列強●")], None, id="two-series-fit"),
        pytest.param([("7", "系列強制スペシャル"), ("8", "")], None, id="different-names"),
        # 泛指占位与大半被遮住的名字说明不了是同一个
        pytest.param([("7", "○○強制")], None, id="placeholder"),
        pytest.param([("7", "系●●●")], None, id="mostly-masked"),
        pytest.param([], None, id="maker-has-none"),
    ],
)
async def test_same_named_series_of_the_maker_is_found(
    repo: Repository, listed: list[tuple[str, str]], expected: str | None
) -> None:
    """影片自己没挂系列, 按名字在同一家片商的系列里认; 对上几个或对不上的仍是未解析."""
    await repo.upsert_metadata("AAA-001", series="系列強制")
    source = _source()
    source.r18_maker_series.return_value = [SeriesRef(id=i, name=n) for i, n in listed]

    result = await _handler(repo, source).handle(SeriesRefreshPayload())

    assert result.result is not None and result.result.resolved == (expected is not None)
    source.r18_maker_series.assert_awaited_once_with("AAA-001")
    catalogs = [await repo.get_series_catalog(i) for i in await repo.list_series_catalog_ids()]
    assert [c.dmm_series_id for c in catalogs if c is not None] == ([expected] if expected else [])


@pytest.mark.asyncio(loop_scope="function")
async def test_network_failures_abort_after_consecutive_errors(repo: Repository) -> None:
    for i in range(8):
        await repo.upsert_metadata(f"AAA-{i:03d}", series=f"系列{i}", source_urls={"dmm": DIGITAL_URL})
    source = _source()
    source.dmm_series.side_effect = SourceError(FailureReason.NETWORK, detail="连不上")

    result = await _handler(repo, source).handle(SeriesRefreshPayload())

    assert not result.success
    assert result.error is not None and "中止" in result.error
    assert result.result is not None and result.result.unresolved == 5
    # 中止时没轮到的系列不记失败, 下次刷新照常从头尝试.
    assert len(await repo.list_series_without_catalog()) == 8
    assert source.dmm_series.await_count == 5
    first = await _series_id(repo, "系列0")
    reason = await repo.get_series_link_error(first)
    assert reason is not None and "连不上" in reason


@pytest.mark.asyncio(loop_scope="function")
async def test_refresh_flags_new_works_after_first_refresh(repo: Repository) -> None:
    await repo.upsert_metadata("A-1", series="系列甲", raw={"dmm": {"series_id": "7", "series": "系列甲"}})
    source = _source()
    handler = _handler(repo, source)

    first = await handler.handle(SeriesRefreshPayload())
    assert first.result is not None and (first.result.refreshed, first.result.new_works) == (1, 2)

    source.list_works.return_value = [*source.list_works.return_value, SeriesWork(number="A-3")]
    second = await handler.handle(SeriesRefreshPayload())
    assert second.result is not None and (second.result.refreshed, second.result.new_works) == (1, 1)

    detail = await repo.get_series_catalog_detail((await repo.list_series_catalog_ids())[0])
    assert detail is not None
    assert {row.work.number: (row.work.is_new, row.status) for row in detail.works} == {
        "A-1": (False, SeriesWorkStatus.METADATA_ONLY),
        "A-2": (False, SeriesWorkStatus.MISSING),
        "A-3": (True, SeriesWorkStatus.MISSING),
    }


@pytest.mark.asyncio(loop_scope="function")
async def test_failed_refresh_is_recorded_and_others_continue(repo: Repository) -> None:
    await repo.upsert_metadata("A-1", series="系列甲", raw={"dmm": {"series_id": "1", "series": "系列甲"}})
    await repo.upsert_metadata("B-1", series="系列乙", raw={"dmm": {"series_id": "2", "series": "系列乙"}})
    source = _source()
    source.list_works.side_effect = [SourceError(FailureReason.TIMEOUT, detail="超时"), source.list_works.return_value]

    result = await _handler(repo, source).handle(SeriesRefreshPayload())

    assert result.success and result.result is not None
    assert (result.result.refreshed, result.result.failed) == (1, 1)
    errors: list[str] = []
    for catalog_id in await repo.list_series_catalog_ids():
        catalog = await repo.get_series_catalog(catalog_id)
        assert catalog is not None
        if catalog.refresh_error:
            errors.append(catalog.refresh_error)
    assert errors == ["DMM 请求失败: 请求超时"]  # (fork) 原因用中文说法


@pytest.mark.asyncio(loop_scope="function")
async def test_empty_listing_is_an_error_not_a_mass_delisting(repo: Repository) -> None:
    await repo.upsert_metadata("A-1", series="系列甲", raw={"dmm": {"series_id": "1", "series": "系列甲"}})
    source = _source()
    handler = _handler(repo, source)
    await handler.handle(SeriesRefreshPayload())

    source.list_works.return_value = []
    result = await handler.handle(SeriesRefreshPayload())

    assert result.result is not None and (result.result.refreshed, result.result.failed) == (0, 1)
    catalog_id = (await repo.list_series_catalog_ids())[0]
    detail = await repo.get_series_catalog_detail(catalog_id)
    assert detail is not None
    assert detail.catalog.refresh_error is not None
    assert all(row.work.in_source for row in detail.works)


@pytest.mark.asyncio(loop_scope="function")
async def test_targets_limit_the_scope(repo: Repository) -> None:
    await repo.upsert_metadata("A-1", series="系列甲", raw={"dmm": {"series_id": "1", "series": "系列甲"}})
    await repo.upsert_metadata("B-1", series="系列乙", raw={"dmm": {"series_id": "2", "series": "系列乙"}})
    source = _source()
    handler = _handler(repo, source)
    await handler.handle(SeriesRefreshPayload())
    source.list_works.reset_mock()

    by_series = await handler.handle(SeriesRefreshPayload(series_id=await _linked_series(repo, "系列甲")))
    assert by_series.result is not None and by_series.result.refreshed == 1
    source.list_works.assert_awaited_once_with("1")
    source.list_works.reset_mock()

    ids = await repo.list_series_catalog_ids()
    by_catalog = await handler.handle(SeriesRefreshPayload(catalog_id=ids[1]))
    assert by_catalog.result is not None and by_catalog.result.refreshed == 1
    source.list_works.assert_awaited_once_with("2")


async def _linked_series(repo: Repository, name: str) -> int:
    for catalog_id in await repo.list_series_catalog_ids():
        detail = await repo.get_series_catalog_detail(catalog_id)
        assert detail is not None
        for series in detail.series:
            if series.name == name:
                return series.id
    raise AssertionError(name)


@pytest.mark.asyncio(loop_scope="function")
async def test_single_series_without_catalog_resolves_only_that_one(repo: Repository) -> None:
    await repo.upsert_metadata("A-1", series="系列甲", raw={"dmm": {"series_id": "1", "series": "系列甲"}})
    await repo.upsert_metadata("B-1", series="系列乙", raw={"dmm": {"series_id": "2", "series": "系列乙"}})
    source = _source()

    result = await _handler(repo, source).handle(SeriesRefreshPayload(series_id=await _series_id(repo, "系列甲")))

    assert result.result is not None and (result.result.resolved, result.result.refreshed) == (1, 1)
    assert [ref.name for ref in await repo.list_series_without_catalog()] == ["系列乙"]
    source.list_works.assert_awaited_once_with("1")


@pytest.mark.asyncio(loop_scope="function")
@pytest.mark.parametrize(
    ("payload", "message"),
    [
        (SeriesRefreshPayload(series_id=99999), "系列 99999 不存在"),
        (SeriesRefreshPayload(catalog_id=99999), "清单 99999 不存在"),
    ],
)
async def test_unknown_targets_fail_without_touching_sources(
    repo: Repository, payload: SeriesRefreshPayload, message: str
) -> None:
    source = _source()
    result = await _handler(repo, source).handle(payload)
    assert not result.success and result.error == message
    source.list_works.assert_not_awaited()


def test_payload_rejects_two_targets() -> None:
    with pytest.raises(ValidationError, match="不能同时指定"):
        SeriesRefreshPayload(series_id=1, catalog_id=1)


def test_payload_subscription_validation() -> None:
    with pytest.raises(ValidationError, match="subscribed_only"):
        SeriesRefreshPayload(subscribed_only=True, series_id=1)
    with pytest.raises(ValidationError, match="subscribed_only"):
        SeriesRefreshPayload(subscribed_only=True, catalog_id=1)
    with pytest.raises(ValidationError, match="subscribe"):
        SeriesRefreshPayload(subscribe=True)
    with pytest.raises(ValidationError, match="subscribe"):
        SeriesRefreshPayload(subscribe=True, catalog_id=1)
    assert SeriesRefreshPayload(subscribe=True, series_id=1).subscribe


@pytest.mark.asyncio(loop_scope="function")
async def test_subscribed_only_refreshes_subscribed_and_skips_resolution(repo: Repository) -> None:
    await repo.upsert_metadata("AAA-001", series="系列甲", raw={"dmm": {"series_id": "111"}})
    await repo.upsert_metadata("BBB-001", series="系列乙", raw={"dmm": {"series_id": "222"}})
    await repo.upsert_metadata("CCC-001", series="系列丙", raw={"dmm": {"series_id": "333"}})
    refs = {ref.name: ref.id for ref in await repo.list_series_without_catalog()}
    one = await repo.link_series_catalog(refs["系列甲"], "111", "甲")
    await repo.link_series_catalog(refs["系列乙"], "222", "乙")
    assert one.id is not None
    await repo.set_series_catalogs_subscribed([one.id], True)
    source = _source()

    result = await _handler(repo, source).handle(SeriesRefreshPayload(subscribed_only=True))

    assert result.success and result.result is not None
    assert (result.result.resolved, result.result.refreshed) == (0, 1)
    source.list_works.assert_awaited_once_with("111")
    assert [r.name for r in await repo.list_series_without_catalog()] == ["系列丙"]  # 未解析的系列没动


@pytest.mark.asyncio(loop_scope="function")
async def test_subscribe_after_resolving(repo: Repository) -> None:
    await repo.upsert_metadata("AAA-001", series="系列甲", raw={"dmm": {"series_id": "111", "series": "系列甲"}})
    await repo.upsert_metadata("BBB-001", series="系列乙", raw={"dmm": {"series_id": "222", "series": "系列乙"}})
    series_id = await _series_id(repo, "系列甲")

    result = await _handler(repo, _source()).handle(SeriesRefreshPayload(series_id=series_id, subscribe=True))

    assert result.success
    subscribed = await repo.list_series_catalog_ids(subscribed_only=True)
    catalog_id = await repo.get_series_catalog_id(series_id)
    assert catalog_id is not None and subscribed == [catalog_id]

    # 已有清单的系列再订阅 (幂等), 另一个系列不受影响.
    again = await _handler(repo, _source()).handle(SeriesRefreshPayload(series_id=series_id, subscribe=True))
    assert again.success and await repo.list_series_catalog_ids(subscribed_only=True) == [catalog_id]


class _FakeImages:
    """图片缓存替身: 记下要下图的番号; ``None`` 表示不到时间不下, 抛错的番号模拟下图出错."""

    def __init__(
        self,
        results: Mapping[str, str | None],
        incomplete: frozenset[str] = frozenset(),
        fail: frozenset[str] = frozenset(),
        failures: Mapping[str, int] | None = None,
    ) -> None:
        self.results = results
        self.failures = failures or {}
        self.incomplete = incomplete
        self.fail = fail
        self.numbers: list[str] = []
        self.dvd_covers: dict[str, list[str]] = {}

    async def fill(self, work: SeriesWork, *, pause: object = None) -> object:
        self.numbers.append(work.number)
        self.dvd_covers[work.number] = work.dvd_covers
        if work.number in self.fail:
            raise OSError("disk full")
        status = self.results.get(work.number)
        failures = self.failures.get(work.number, 1)
        incomplete = work.number in self.incomplete
        return (
            None
            if status is None
            else type("Cached", (), {"status": status, "failures": failures, "stills_incomplete": incomplete})()
        )


@pytest.mark.asyncio(loop_scope="function")
async def test_refresh_caches_images_and_counts_results(repo: Repository) -> None:
    """刷新清单后逐部下图; 下图出错的作品跳过, 不影响清单刷新本身."""
    await repo.upsert_metadata("YMDD-454", series="系列甲", raw={"dmm": {"series_id": "111", "series": "系列甲"}})
    source = _source()
    source.list_works.return_value = [SeriesWork(number=n) for n in ("A-1", "A-2", "A-3", "A-4")]
    images = _FakeImages({"A-1": "cached", "A-2": "not_found", "A-3": None}, fail=frozenset({"A-4"}))
    factory = AsyncMock(spec=CrawlerFactory)
    factory.get_series_source.return_value = source
    handler = SeriesRefreshHandler(repo, factory, images)  # type: ignore[arg-type]

    result = await handler.handle(SeriesRefreshPayload())

    assert result.success and result.result is not None
    assert images.numbers == ["A-1", "A-2", "A-3", "A-4"]
    assert (result.result.refreshed, result.result.images_cached, result.result.images_not_found) == (1, 1, 1)


@pytest.mark.asyncio(loop_scope="function")
async def test_refresh_passes_dvd_covers_of_the_origin(repo: Repository) -> None:
    """下图时带上同编号商品与种类判定记下的原片的 DVD 封套候选; 没有商品编号的作品照常下图."""
    await repo.upsert_metadata("YMDD-454", series="系列甲", raw={"dmm": {"series_id": "111", "series": "系列甲"}})
    title = "制服の彼女と過ごす放課後の長い長い物語"
    source = _source()
    source.list_works.return_value = [
        SeriesWork(number="ABC-010", content_id="1abc00010", title=title, release="2020-01-01"),
        SeriesWork(number="ABC-010BOD", content_id="1abc010bod", title=f"{title}（BOD）", release="2021-01-01"),
        SeriesWork(number="A-1", title="別の作品"),
    ]
    images = _FakeImages({})
    factory = AsyncMock(spec=CrawlerFactory)
    factory.get_series_source.return_value = source

    result = await SeriesRefreshHandler(repo, factory, images).handle(SeriesRefreshPayload())  # type: ignore[arg-type]

    assert result.success
    jacket = "https://pics.dmm.co.jp/mono/movie/adult/1abc010/1abc010pl.jpg"
    assert {number: jacket in urls for number, urls in images.dvd_covers.items()} == {
        "ABC-010": True,
        "ABC-010BOD": True,
        "A-1": False,
    }


@pytest.mark.asyncio(loop_scope="function")
async def test_refresh_stops_downloading_images_after_consecutive_transient_failures(repo: Repository) -> None:
    """连续 5 部作品临时下不到封面 (failed) 就停止本次下图, 清单刷新本身不受影响; 中间下到的会让计数清零."""
    await repo.upsert_metadata("YMDD-454", series="系列甲", raw={"dmm": {"series_id": "111", "series": "系列甲"}})
    source = _source()
    numbers = [f"A-{n}" for n in range(1, 11)]
    source.list_works.return_value = [SeriesWork(number=n) for n in numbers]
    images = _FakeImages(dict.fromkeys(numbers, "failed") | {"A-3": "cached"})
    factory = AsyncMock(spec=CrawlerFactory)
    factory.get_series_source.return_value = source
    handler = SeriesRefreshHandler(repo, factory, images)  # type: ignore[arg-type]  # ty: ignore[invalid-argument-type]

    result = await handler.handle(SeriesRefreshPayload())

    assert result.success and result.result is not None
    # A-1, A-2 失败, A-3 下到 (清零), 之后 A-4 ~ A-8 连续 5 次失败, 停止, A-9 / A-10 不再试.
    assert images.numbers == numbers[:8]
    assert (result.result.refreshed, result.result.images_cached, result.result.images_not_found) == (1, 1, 0)


@pytest.mark.asyncio(loop_scope="function")
async def test_refresh_retrying_failures_do_not_stop_new_works(repo: Repository) -> None:
    """重试中的旧作品再失败 (failures > 1) 不计入连续失败, 后面的新作品照常下图."""
    await repo.upsert_metadata("YMDD-454", series="系列甲", raw={"dmm": {"series_id": "111", "series": "系列甲"}})
    source = _source()
    numbers = [f"A-{n}" for n in range(1, 9)]
    source.list_works.return_value = [SeriesWork(number=n) for n in numbers]
    old = {f"A-{n}": 3 for n in range(1, 7)}
    images = _FakeImages(dict.fromkeys(numbers, "failed") | {"A-8": "cached"}, failures=old)
    factory = AsyncMock(spec=CrawlerFactory)
    factory.get_series_source.return_value = source
    handler = SeriesRefreshHandler(repo, factory, images)  # type: ignore[arg-type]  # ty: ignore[invalid-argument-type]

    result = await handler.handle(SeriesRefreshPayload())

    assert result.success and result.result is not None
    assert images.numbers == numbers and result.result.images_cached == 1


@pytest.mark.asyncio(loop_scope="function")
async def test_refresh_skips_works_already_in_library(repo: Repository) -> None:
    """片库里已有同号影片 (大小写不敏感) 的作品不下图, 页面改用影片封面."""
    await repo.upsert_metadata("YMDD-454", series="系列甲", raw={"dmm": {"series_id": "111", "series": "系列甲"}})
    await repo.upsert_metadata("a-2", thumb_urls=["/api/resources/a2.jpg"])
    source = _source()
    source.list_works.return_value = [SeriesWork(number=n) for n in ("A-1", "A-2", "A-3")]
    images = _FakeImages({"A-1": "cached", "A-3": "cached"})
    factory = AsyncMock(spec=CrawlerFactory)
    factory.get_series_source.return_value = source
    handler = SeriesRefreshHandler(repo, factory, images)  # type: ignore[arg-type]  # ty: ignore[invalid-argument-type]

    await handler.handle(SeriesRefreshPayload())

    assert images.numbers == ["A-1", "A-3"]


@pytest.mark.asyncio(loop_scope="function")
async def test_refresh_retried_incomplete_stills_are_not_counted_as_cached(repo: Repository) -> None:
    """补剧照又临时失败 (cached 且 stills_incomplete, failures > 1): 不算本次缓存成功, 也不清零连续失败计数."""
    await repo.upsert_metadata("YMDD-454", series="系列甲", raw={"dmm": {"series_id": "111", "series": "系列甲"}})
    source = _source()
    numbers = [f"A-{n}" for n in range(1, 8)]
    source.list_works.return_value = [SeriesWork(number=n) for n in numbers]
    # A-1 ~ A-4 首次失败 (计数 4); A-5 补剧照又失败 (不清零); A-6 首次失败 (计数 5, 停止); A-7 不再试.
    results = dict.fromkeys(numbers, "failed") | {"A-5": "cached"}
    images = _FakeImages(results, failures={"A-5": 3}, incomplete=frozenset({"A-5"}))
    factory = AsyncMock(spec=CrawlerFactory)
    factory.get_series_source.return_value = source
    handler = SeriesRefreshHandler(repo, factory, images)  # type: ignore[arg-type]  # ty: ignore[invalid-argument-type]

    result = await handler.handle(SeriesRefreshPayload())

    assert result.result is not None
    assert images.numbers == numbers[:6]
    assert result.result.images_cached == 0


@pytest.mark.asyncio(loop_scope="function")
async def test_refresh_downloads_library_works_without_cover(repo: Repository) -> None:
    """片库里有同号影片但没有封面: 照常下图 (只有拿到片库封面的才跳过)."""
    await repo.upsert_metadata("YMDD-454", series="系列甲", raw={"dmm": {"series_id": "111", "series": "系列甲"}})
    await repo.upsert_metadata("A-2")
    await repo.upsert_metadata("A-3", thumb_urls=["/api/resources/a3.jpg"])
    source = _source()
    source.list_works.return_value = [SeriesWork(number=n) for n in ("A-1", "A-2", "A-3")]
    images = _FakeImages({"A-1": "cached", "A-2": "cached", "A-3": "cached"})
    factory = AsyncMock(spec=CrawlerFactory)
    factory.get_series_source.return_value = source
    handler = SeriesRefreshHandler(repo, factory, images)  # type: ignore[arg-type]  # ty: ignore[invalid-argument-type]

    await handler.handle(SeriesRefreshPayload())

    assert images.numbers == ["A-1", "A-2"]


@pytest.mark.asyncio(loop_scope="function")
async def test_collab_series_is_not_linked_to_the_other_series_catalog(repo: Repository) -> None:
    """联动作品: 系列名对不上、且该清单已有名字对得上的本地系列, 就不关联, 记为未解析."""
    await repo.upsert_metadata("AAA-001", series="一般男女モニタリングAV")
    await repo.upsert_metadata("AAA-002", series="マジックミラー便／MM便")
    refs = {ref.name: ref.id for ref in await repo.list_series_without_catalog()}
    await repo.link_series_catalog(refs["一般男女モニタリングAV"], "718", "一般男女モニタリングAV")
    source = _source()
    source.r18_series.return_value = SeriesRef(id="718", name="一般男女モニタリングAV")

    result = await _handler(repo, source).handle(SeriesRefreshPayload(series_id=refs["マジックミラー便／MM便"]))

    assert result.success and result.result is not None
    assert (result.result.resolved, result.result.unresolved) == (0, 1)
    assert await repo.get_series_catalog_id(refs["マジックミラー便／MM便"]) is None
    assert "联动作品" in (await repo.get_series_link_error(refs["マジックミラー便／MM便"]) or "")


_IDENTITY = {"_identity": {"state": "excluded"}}


@pytest.mark.asyncio(loop_scope="function")
@pytest.mark.parametrize(
    ("snapshots", "expected", "doubt"),
    [
        pytest.param([{"dmm": {"series_id": "111", "series": "系列甲"}}], "111", None, id="moved"),
        pytest.param([{"r18dev:jp": {"series_id": "111", "series": "系列甲"}}], "111", None, id="moved-by-r18dev"),
        pytest.param([{"dmm": {"series_id": "111", "series": "系●甲"}}], "111", None, id="moved-masked-name"),
        # 关联的 ID 仍有快照给出: 同名系列在 DMM 有两个编号, 不动.
        pytest.param(
            [
                {"dmm": {"series_id": "111", "series": "系列甲"}},
                {"r18dev:jp": {"series_id": "900", "series": "系列甲"}},
            ],
            "900",
            None,
            id="linked-id-still-given",
        ),
        # 同一部片上镜像给的是别家的同名系列: DMM 页面给了就只认它.
        pytest.param(
            [
                {
                    "dmm": {"series_id": "111", "series": "系列甲"},
                    "r18dev:jp": {"series_id": "900", "series": "系列甲"},
                }
            ],
            "111",
            None,
            id="moved-dmm-page-over-mirror",
        ),
        # 定不下改到哪个: 保留并写明原因.
        pytest.param(
            [{"dmm": {"series_id": "111", "series": "系列甲"}}, {"dmm": {"series_id": "222", "series": "系列甲"}}],
            "900",
            "111, 222",
            id="ambiguous",
        ),
        # 不算依据的快照: 别的系列、旧数据、另一部片、旧 NFO、没有 ID.
        pytest.param([{"dmm": {"series_id": "111", "series": "系列丁"}}], "900", None, id="other-series"),
        pytest.param([{"dmm": {"series_id": "111", "series": "系列甲", "_stale": {}}}], "900", None, id="stale"),
        pytest.param([{"dmm": {"series_id": "111", "series": "系列甲", **_IDENTITY}}], "900", None, id="excluded"),
        pytest.param([{"local_nfo": {"series_id": "111", "series": "系列甲"}}], "900", None, id="legacy-nfo"),
        pytest.param([{"dmm": {"series_id": "", "series": "系列甲"}}, {}], "900", None, id="no-id"),
    ],
)
async def test_wrong_link_is_moved_to_the_series_id_given_by_the_films(
    repo: Repository, snapshots: list[dict[str, dict[str, object]]], expected: str, doubt: str | None
) -> None:
    for index, raw in enumerate(snapshots):
        await repo.upsert_metadata(f"AAA-00{index}", series="系列甲", raw=raw)
    series_id = await _series_id(repo, "系列甲")
    wrong = await repo.link_series_catalog(series_id, "900", "系列乙")
    assert wrong.id is not None
    await repo.set_series_catalogs_subscribed([wrong.id], True)
    source = _source()

    result = await _handler(repo, source).handle(SeriesRefreshPayload())

    assert result.success and result.result is not None
    catalog_id = await repo.get_series_catalog_id(series_id)
    catalog = await repo.get_series_catalog(catalog_id) if catalog_id is not None else None
    assert catalog is not None and catalog.dmm_series_id == expected
    assert result.result.resolved == (1 if expected != "900" else 0)
    # 改到的清单当次就刷新, 并沿用订阅.
    assert expected in {call.args[0] for call in source.list_works.await_args_list}
    assert catalog.id in await repo.list_series_catalog_ids(subscribed_only=True)
    listed = {row.series.name: row.error for row in await repo.list_unresolved_series()}
    if doubt is None:
        assert listed == {}
    else:
        assert doubt in listed["系列甲"] and "900" in listed["系列甲"]


@pytest.mark.asyncio(loop_scope="function")
async def test_wrong_link_stays_when_the_right_one_is_a_collab_then_clears(repo: Repository) -> None:
    """改过去会成为联动作品错挂的保留原关联; 影片的 ID 与关联一致后, 记下的原因清掉. 只刷新一个系列时也核对."""
    owner, collab = "一般男女モニタリングAV", "マジックミラー便／MM便"
    await repo.upsert_metadata("AAA-001", series=owner)
    await repo.upsert_metadata("AAA-002", series=collab, raw={"dmm": {"series_id": "718", "series": collab}})
    refs = {ref.name: ref.id for ref in await repo.list_series_without_catalog()}
    await repo.link_series_catalog(refs[owner], "718", owner)
    await repo.link_series_catalog(refs[collab], "900", collab)
    handler = _handler(repo, _source())

    await handler.handle(SeriesRefreshPayload(series_id=refs[collab]))
    (row,) = await repo.list_unresolved_series()
    assert row.series.name == collab and "联动作品" in row.error and "718" in row.error
    assert await repo.get_series_catalog_id(refs[collab]) is not None

    await repo.upsert_metadata("AAA-003", series=collab, raw={"dmm": {"series_id": "900", "series": collab}})
    await handler.handle(SeriesRefreshPayload(series_id=refs[collab]))
    assert await repo.list_unresolved_series() == []


@pytest.mark.asyncio(loop_scope="function")
async def test_single_catalog_refresh_rechecks_only_its_own_links(repo: Repository) -> None:
    await repo.upsert_metadata("AAA-001", series="系列甲", raw={"dmm": {"series_id": "111", "series": "系列甲"}})
    await repo.upsert_metadata("BBB-001", series="系列乙", raw={"dmm": {"series_id": "222", "series": "系列乙"}})
    refs = {ref.name: ref.id for ref in await repo.list_series_without_catalog()}
    first = await repo.link_series_catalog(refs["系列甲"], "900", "系列丙")
    second = await repo.link_series_catalog(refs["系列乙"], "901", "系列丁")
    source = _source()

    await _handler(repo, source).handle(SeriesRefreshPayload(catalog_id=first.id))

    assert [call.args[0] for call in source.list_works.await_args_list] == ["900", "111"]
    assert await repo.get_series_catalog_id(refs["系列乙"]) == second.id

    # 按系列刷新: 只刷新、只订阅它现在的清单, 不动原来那张.
    source.list_works.reset_mock()
    await _handler(repo, source).handle(SeriesRefreshPayload(series_id=refs["系列乙"], subscribe=True))
    assert [call.args[0] for call in source.list_works.await_args_list] == ["222"]
    assert await repo.list_series_catalog_ids(subscribed_only=True) == [
        await repo.get_series_catalog_id(refs["系列乙"])
    ]


@pytest.mark.asyncio(loop_scope="function")
async def test_prune_links_task_previews_then_cleans(repo: Repository) -> None:
    await repo.upsert_metadata("AAA-001", series="一般男女モニタリングAV")
    await repo.upsert_metadata("AAA-002", series="マジックミラー便／MM便")
    refs = {ref.name: ref.id for ref in await repo.list_series_without_catalog()}
    for name in refs:
        await repo.link_series_catalog(refs[name], "718", "一般男女モニタリングAV")
    source = _source()
    handler = _handler(repo, source)

    preview = await handler.handle(SeriesRefreshPayload(prune_links=True, dry_run=True))
    assert preview.result is not None and preview.result.links_removed == {"foreign": 1}
    assert await repo.get_series_catalog_id(refs["マジックミラー便／MM便"]) is not None

    done = await handler.handle(SeriesRefreshPayload(prune_links=True))
    assert done.result is not None and done.result.links_removed == {"foreign": 1}
    assert await repo.get_series_catalog_id(refs["マジックミラー便／MM便"]) is None
    source.list_works.assert_not_called()


def test_payload_prune_links_validation() -> None:
    assert SeriesRefreshPayload(prune_links=True, dry_run=True).prune_links
    cases: list[dict[str, Any]] = [{"prune_links": True, "reclassify": True}, {"prune_links": True, "catalog_id": 1}]
    for kwargs in cases:
        with pytest.raises(ValidationError):
            SeriesRefreshPayload(**kwargs)


@pytest.mark.asyncio(loop_scope="function")
async def test_full_refresh_skips_orphan_catalogs_and_settled_collab_series(repo: Repository) -> None:
    """全量刷新: 没有关联也没订阅的孤儿清单不联网; 已判为联动作品的系列不重复解析."""
    await repo.upsert_metadata("AAA-001", series="一般男女モニタリングAV")
    await repo.upsert_metadata("AAA-002", series="マジックミラー便／MM便")
    refs = {ref.name: ref.id for ref in await repo.list_series_without_catalog()}
    kept = await repo.link_series_catalog(refs["一般男女モニタリングAV"], "718", "一般男女モニタリングAV")
    orphan = await repo.link_series_catalog(refs["マジックミラー便／MM便"], "149", "孤儿清单")
    # 改记为未解析后, 清单 149 没有任何本地系列关联了 (孤儿).
    await repo.mark_series_unresolved(refs["マジックミラー便／MM便"], "疑为联动作品: 名字与 DMM 系列对不上")
    source = _source()
    source.r18_series.return_value = SeriesRef(id="718", name="一般男女モニタリングAV")

    result = await _handler(repo, source).handle(SeriesRefreshPayload())

    assert result.success and result.result is not None
    source.r18_series.assert_not_called()  # 联动作品不再解析
    assert [call.args[0] for call in source.list_works.await_args_list] == ["718"]
    assert kept.id is not None and orphan.id is not None
    assert result.result.refreshed == 1


@pytest.mark.asyncio(loop_scope="function")
async def test_series_without_dmm_id_is_linked_by_its_films(repo: Repository) -> None:
    """按名字查不到 DMM 系列 ID 的本地系列, 本地影片大多出现在某个清单里时关联到那个清单."""
    await repo.upsert_metadata("SEED-001", series="种子系列")
    seed = next(r for r in await repo.list_series_without_catalog() if r.name == "种子系列")
    catalog = await repo.link_series_catalog(seed.id, "643", "僕と○○の異世界性活")
    await repo.apply_series_works(
        catalog.id or 0, [SeriesWork(number=f"AAA-00{i}", title="t", release="2020-01-01") for i in range(1, 5)]
    )
    for i in range(1, 4):
        await repo.upsert_metadata(f"AAA-00{i}", series="異世界性活")
    source = _source()  # r18 与 DMM 都查不到
    target = next(r for r in await repo.list_series_without_catalog() if r.name == "異世界性活")

    result = await _handler(repo, source).handle(SeriesRefreshPayload(series_id=target.id))

    assert result.success and result.result is not None
    assert (result.result.resolved, result.result.unresolved) == (1, 0)
    assert await repo.get_series_catalog_id(target.id) == catalog.id


class _ConcurrentImages:
    """图片缓存替身: 每部作品下图要让出几次事件循环, 记下同时在下的最多几部与收到的等待函数."""

    def __init__(self) -> None:
        self.active = 0
        self.peak = 0
        self.numbers: list[str] = []
        self.pauses: set[object] = set()

    async def fill(self, work: SeriesWork, *, pause: object = None) -> object:
        self.numbers.append(work.number)
        self.pauses.add(pause)
        self.active += 1
        self.peak = max(self.peak, self.active)
        for _ in range(3):
            await asyncio.sleep(0)
        self.active -= 1
        return type("Cached", (), {"status": "cached", "failures": 0, "stills_incomplete": False})()


@pytest.mark.asyncio(loop_scope="function")
@pytest.mark.parametrize(
    ("pace", "works", "peak"),
    [
        pytest.param(None, 10, 4, id="dmm-default-parallel-4"),
        pytest.param(SeriesImageDownload(parallel=True, workers=2), 10, 2, id="workers-2"),
        pytest.param(SeriesImageDownload(parallel=False, workers=8), 10, 1, id="single"),
        pytest.param(SeriesImageDownload(parallel=True, workers=16), 3, 3, id="fewer-works-than-workers"),
    ],
)
async def test_refresh_downloads_images_with_site_pace(
    repo: Repository, pace: SeriesImageDownload | None, works: int, peak: int
) -> None:
    """DMM 一览的作品按 DMM 的节奏下图: 多线程时同时下的部数不超过设置, 关闭时一部一部下; 每部都下且只下一次."""
    await repo.upsert_metadata("YMDD-454", series="系列甲", raw={"dmm": {"series_id": "111", "series": "系列甲"}})
    source = _source()
    numbers = [f"A-{n}" for n in range(1, works + 1)]
    source.list_works.return_value = [SeriesWork(number=n) for n in numbers]
    images = _ConcurrentImages()
    factory = AsyncMock(spec=CrawlerFactory)
    factory.get_series_source.return_value = source
    config = SeriesCatalogConfig() if pace is None else SeriesCatalogConfig(image_download={"dmm": pace})
    handler = SeriesRefreshHandler(repo, factory, images, pacing=lambda: config)  # type: ignore[arg-type]  # ty: ignore[invalid-argument-type]

    result = await handler.handle(SeriesRefreshPayload())

    assert result.result is not None and result.result.images_cached == works
    assert sorted(images.numbers) == sorted(numbers) and images.peak == peak
    assert images.pauses == {None}  # 默认不等


@pytest.mark.asyncio(loop_scope="function")
async def test_refresh_downloads_duplicate_numbers_once(repo: Repository) -> None:
    """一览里同号出现两次: 几部同时下时也只下一次, 不会两份同时写一个目录."""
    await repo.upsert_metadata("YMDD-454", series="系列甲", raw={"dmm": {"series_id": "111", "series": "系列甲"}})
    source = _source()
    source.list_works.return_value = [SeriesWork(number=n) for n in ("A-1", "A-2", "A-1", "A-3", "A-2")]
    images = _ConcurrentImages()
    factory = AsyncMock(spec=CrawlerFactory)
    factory.get_series_source.return_value = source
    handler = SeriesRefreshHandler(repo, factory, images)  # type: ignore[arg-type]  # ty: ignore[invalid-argument-type]

    await handler.handle(SeriesRefreshPayload())

    assert sorted(images.numbers) == ["A-1", "A-2", "A-3"]


@pytest.mark.asyncio(loop_scope="function")
@pytest.mark.asyncio(loop_scope="function")
@pytest.mark.parametrize(
    ("pace", "low", "high"),
    [
        pytest.param(SeriesImageDownload(interval_s=1.5), 1.5, 1.5, id="fixed"),
        pytest.param(SeriesImageDownload(interval_s=1.5, interval_max_s=9.0), 1.5, 1.5, id="fixed-ignores-max"),
        pytest.param(
            SeriesImageDownload(interval=SeriesImageInterval.RANDOM, interval_s=0.5, interval_max_s=2.0),
            0.5,
            2.0,
            id="random",
        ),
        pytest.param(
            SeriesImageDownload(interval=SeriesImageInterval.RANDOM, interval_s=0.0, interval_max_s=2.0),
            0.0,
            2.0,
            id="random-from-zero",
        ),
        pytest.param(
            SeriesImageDownload(interval=SeriesImageInterval.RANDOM, interval_s=1.0, interval_max_s=1.0),
            1.0,
            1.0,
            id="random-equal-bounds",
        ),
    ],
)
async def test_image_pause_waits_fixed_or_random(pace: SeriesImageDownload, low: float, high: float) -> None:
    waits: list[float] = []

    async def sleep(seconds: float) -> None:
        waits.append(seconds)

    pause = image_pause(pace, sleep)
    assert pause is not None
    for _ in range(200):
        await pause()
    assert all(low <= w <= high for w in waits) and len(waits) == 200
    assert (len(set(waits)) > 1) is (high > low)


@pytest.mark.parametrize(
    "pace",
    [
        SeriesImageDownload(),
        SeriesImageDownload(interval_s=0.0, interval_max_s=5.0),
        SeriesImageDownload(interval=SeriesImageInterval.RANDOM),
    ],
)
def test_image_pause_none_when_no_wait(pace: SeriesImageDownload) -> None:
    """固定 0 秒、随机上下限都是 0: 不等."""
    assert image_pause(pace) is None


@pytest.mark.asyncio(loop_scope="function")
async def test_failed_mirror_query_keeps_listed_marks_and_says_so(repo: Repository) -> None:
    """(fork) 只在官方资料库有的作品, 查询失败的那次刷新不标成来源已无; 结果与清单写明哪步没查成."""
    await repo.upsert_metadata("A-1", series="系列甲", raw={"dmm": {"series_id": "111", "series": "系列甲"}})
    source = _source()
    handler = _handler(repo, source)
    series_id = await _series_id(repo, "系列甲")
    await handler.handle(SeriesRefreshPayload(series_id=series_id))
    source.list_works.side_effect = SeriesLookupError("作品查询", [SeriesWork(number="A-1")])

    done = await handler.handle(SeriesRefreshPayload(series_id=series_id))

    catalog_id = await repo.get_series_catalog_id(series_id)
    assert catalog_id is not None
    rows = {r.number: r for r in await repo.list_series_catalog_works(catalog_id)}
    assert rows["A-2"].in_source
    catalog = await repo.get_series_catalog(catalog_id)
    assert catalog is not None and catalog.refresh_error is not None and "作品查询" in catalog.refresh_error
    assert done.result is not None and any("作品查询" in line for line in done.result.warnings)


@pytest.mark.asyncio(loop_scope="function")
async def test_failed_maker_series_lookup_is_reported_not_unfound(repo: Repository) -> None:
    await repo.upsert_metadata("AAA-001", series="系列甲")
    source = _source()
    source.r18_maker_series.side_effect = SeriesLookupError("片商系列列表")

    done = await _handler(repo, source).handle(SeriesRefreshPayload(series_id=await _series_id(repo, "系列甲")))

    assert done.result is not None and done.result.unresolved == 1
    assert any("片商系列列表" in line for line in done.result.warnings)


@pytest.mark.asyncio(loop_scope="function")
async def test_foreign_verdict_is_reopened_only_when_its_basis_changes(repo: Repository) -> None:
    """(fork) 「疑为联动作品」记下依据; 来源快照变了撤掉重判."""
    await repo.upsert_metadata("A-1", series="联动甲", raw={"dmm": {"series_id": "111", "series": "联动甲"}})
    ref = (await repo.list_series_without_catalog())[0]
    await repo.mark_series_unresolved(ref.id, "疑为联动作品: 对不上")

    assert await repo.reopen_foreign_series_links() == []
    assert await repo.list_series_without_catalog() == []

    await repo.upsert_metadata("A-1", raw={"dmm": {"series_id": "222", "series": "联动甲"}})
    assert await repo.reopen_foreign_series_links() == ["联动甲"]
    assert [r.name for r in await repo.list_series_without_catalog()] == ["联动甲"]


@pytest.mark.asyncio(loop_scope="function")
async def test_foreign_verdict_is_reopened_when_the_catalog_side_changes(repo: Repository) -> None:
    """(fork, Q239) 结论靠的是清单名和清单名下的其它系列: 那一边变了也要重判, 日志里看得到重判与结果."""
    await repo.upsert_metadata("AAA-001", series="一般男女モニタリングAV")
    await repo.upsert_metadata("AAA-002", series="マジックミラー便／MM便")
    refs = {ref.name: ref.id for ref in await repo.list_series_without_catalog()}
    await repo.link_series_catalog(refs["一般男女モニタリングAV"], "718", "一般男女モニタリングAV")
    foreign = refs["マジックミラー便／MM便"]
    conflict = await repo.series_link_conflict("マジックミラー便／MM便", "718", None)
    assert conflict is not None
    await repo.mark_series_unresolved(foreign, conflict)
    assert await repo.reopen_foreign_series_links() == []

    # 清单自己的系列没了影片: 全量刷新清掉它的关联, 联动作品的结论随之不成立
    await repo.upsert_metadata("AAA-001", series="别的系列")
    source = _source()
    source.r18_series.return_value = SeriesRef(id="718", name="一般男女モニタリングAV")
    with structlog.testing.capture_logs() as logs:
        await _handler(repo, source).handle(SeriesRefreshPayload())

    events = {e["event"]: e for e in logs}
    assert events["foreign series verdicts reopened"]["series"] == ["マジックミラー便／MM便"]
    assert events["foreign series verdict rechecked"]["catalog"] == await repo.get_series_catalog_id(foreign)
    assert await repo.get_series_catalog_id(foreign) is not None


@pytest.mark.asyncio(loop_scope="function")
async def test_pruned_foreign_verdicts_are_stable(repo: Repository) -> None:
    """(fork, Q239) 清理时改记的几条结论, 依据按改记完的清单算, 紧接着不会又被撤掉."""
    names = ["一般男女モニタリングAV", "マジックミラー便／MM便", "全く別の企画"]
    for i, name in enumerate(names):
        await repo.upsert_metadata(f"AAA-00{i}", series=name)
    refs = {ref.name: ref.id for ref in await repo.list_series_without_catalog()}
    for name in names:
        await repo.link_series_catalog(refs[name], "718", "一般男女モニタリングAV")

    assert (await repo.prune_series_catalog_links()).removed == {"foreign": 2}
    assert await repo.reopen_foreign_series_links() == []


async def _merged_series(repo: Repository) -> int:
    """两个 DMM 系列 (100 与 200) 在库里并成一个, 清单关联在 100 上; 返回清单 id."""
    await repo.upsert_metadata(
        "AAA-001", series="緊縛されて無理やり○○", raw={"dmm": {"series_id": "100", "series": "緊縛されて無理や●○○"}}
    )
    await repo.upsert_metadata(
        "BBB-001", series="緊縛されて無理矢理○○", raw={"dmm": {"series_id": "200", "series": "緊縛されて無理矢●○○"}}
    )
    refs = {ref.name: ref.id for ref in await repo.list_series_without_catalog()}
    catalog = await repo.link_series_catalog(refs["緊縛されて無理やり○○"], "100", "緊縛されて無理やり○○")
    assert catalog.id is not None
    await repo.apply_series_works(catalog.id, [SeriesWork(number="AAA-001")])
    facets, _ = await repo.list_facets(FacetKind.SERIES)
    items = {item.name: item.id for item in facets}
    await repo.merge_facets(FacetKind.SERIES, items["緊縛されて無理やり○○"], [items["緊縛されて無理矢理○○"]])
    return catalog.id


def _by_series(works: Mapping[str, list[str] | Exception]) -> AsyncMock:
    source = _source()

    async def list_works(series_id: str) -> list[SeriesWork]:
        found = works[series_id]
        if isinstance(found, Exception):
            raise found
        return [SeriesWork(number=number) for number in found]

    source.list_works.side_effect = list_works
    return source


@pytest.mark.asyncio(loop_scope="function")
async def test_merged_series_brings_the_second_series_works(repo: Repository) -> None:
    """(fork, Q534) 本地系列并了两个 DMM 系列 ID: 第二个的作品也进系列页, 补进来的旧作品不标「新」; 之后它的新作照标."""
    catalog_id = await _merged_series(repo)
    works = {"100": ["AAA-001"], "200": ["BBB-001", "BBB-002"]}

    result = await _handler(repo, _by_series(works)).handle(SeriesRefreshPayload(catalog_id=catalog_id))

    assert result.result is not None and result.result.new_works == 0
    rows = {row.number: row for row in await repo.list_series_catalog_works(catalog_id)}
    assert sorted(rows) == ["AAA-001", "BBB-001", "BBB-002"]
    assert not any(row.is_new for row in rows.values())

    works["200"].append("BBB-003")
    later = await _handler(repo, _by_series(works)).handle(SeriesRefreshPayload(catalog_id=catalog_id))
    assert later.result is not None and later.result.new_works == 1


@pytest.mark.asyncio(loop_scope="function")
async def test_merged_series_fetch_failure_keeps_its_works_listed(repo: Repository) -> None:
    """(fork, Q534) 第二个系列这次没查成: 它的作品不标「来源已无」, 结果里有提醒."""
    catalog_id = await _merged_series(repo)
    works = {"100": ["AAA-001"], "200": ["BBB-001"]}
    await _handler(repo, _by_series(works)).handle(SeriesRefreshPayload(catalog_id=catalog_id))

    broken = {"100": ["AAA-001"], "200": SourceError(FailureReason.TIMEOUT)}
    result = await _handler(repo, _by_series(broken)).handle(SeriesRefreshPayload(catalog_id=catalog_id))

    assert result.result is not None and any("200" in line for line in result.result.warnings)
    assert all(row.in_source for row in await repo.list_series_catalog_works(catalog_id))


@pytest.mark.asyncio(loop_scope="function")
async def test_merged_series_ids_skip_other_series_and_unmerged_names(repo: Repository) -> None:
    """(fork, Q534) 没并过名字的另一个 ID 不取; 另一个本地系列关联着的 ID 不取."""
    catalog_id = await _merged_series(repo)
    assert await repo.list_merged_series_ids(catalog_id) == ["200"]
    await repo.upsert_metadata("CCC-001", series="別物", raw={"dmm": {"series_id": "300", "series": "別物"}})
    await repo.upsert_metadata(
        "CCC-002", series="緊縛されて無理やり○○", raw={"dmm": {"series_id": "300", "series": "別物"}}
    )
    assert await repo.list_merged_series_ids(catalog_id) == ["200"]
    await repo.upsert_metadata("DDD-001", series="乙系列")
    other = next(r for r in await repo.list_series_without_catalog() if r.name == "乙系列")
    await repo.link_series_catalog(other.id, "200", "乙系列")
    assert await repo.list_merged_series_ids(catalog_id) == []
