"""(fork) 刷新时并入 MGStage 一览: 检索键的找法与复用、空结果与失败的处理、详情补发售日. 来源用替身, 不联网."""

import asyncio
from unittest.mock import AsyncMock

import pytest

from amane.config.manager import SeriesCatalogConfig, SeriesImageDownload
from amane.crawlers.factory import CrawlerFactory
from amane.crawlers.models import MediaMetadata, SeriesWork
from amane.crawlers.series import SeriesCatalogSource
from amane.db.repository import Repository
from amane.handlers import SeriesRefreshHandler, SeriesRefreshPayload
from amane.net.errors import RequestError

DMM_WORKS = [SeriesWork(number="AB-001", title="作品一"), SeriesWork(number="AB-002", title="作品二")]


def _source(mgstage: dict[str, list[SeriesWork] | Exception]) -> AsyncMock:
    """``mgstage``: 检索键 -> 一览 (或请求异常); 没列出的键是空一览 (系列不存在)."""

    async def works(key: str) -> list[SeriesWork]:
        found = mgstage.get(key, [])
        if isinstance(found, Exception):
            raise found
        return found

    source = AsyncMock(spec=SeriesCatalogSource)
    source.r18_series.return_value = None
    source.dmm_series.return_value = None
    source.dmm_mono_series.return_value = None
    source.work_traits.return_value = None
    source.list_works.return_value = DMM_WORKS
    source.has_mgstage = True
    source.mgstage_works.side_effect = works
    source.mgstage_detail.return_value = MediaMetadata(
        number="X", title="t", release="2021-05-01", release_digital="2021-04-01", runtime=95
    )
    return source


async def _catalog(repo: Repository, raw_names: list[str]) -> int:
    """系列甲关联一张清单, 名下影片的 MGStage 快照各写一个系列名."""
    for i, name in enumerate(raw_names or [""]):
        raw: dict[str, dict[str, object]] = {"mgstage": {"series": name}} if name else {}
        await repo.upsert_metadata(f"AB-{i + 1:03d}", series="系列甲", raw=raw)
    ref = next(r.id for r in await repo.list_series_without_catalog() if r.name == "系列甲")
    catalog = await repo.link_series_catalog(ref, "100", "系列甲")
    assert catalog.id is not None
    return catalog.id


async def _refresh(repo: Repository, source: AsyncMock, catalog_id: int) -> tuple[int, int]:
    factory = AsyncMock(spec=CrawlerFactory)
    factory.get_series_source.return_value = source
    result = await SeriesRefreshHandler(repo, factory).handle(SeriesRefreshPayload(catalog_id=catalog_id))
    assert result.success and result.result is not None
    return result.result.mgstage_merged, result.result.mgstage_failed


@pytest.mark.asyncio(loop_scope="function")
@pytest.mark.parametrize(
    ("raw_names", "listings", "key", "probes"),
    [
        # 快照写的系列名多的先试; 第一个候选的一览与本地影片没有同号 (同名的别的系列), 换下一个.
        (
            ["系列 MGS", "系列 MGS", "别名"],
            {"系列 MGS_0": [SeriesWork(number="ZZ-001")], "别名_0": [SeriesWork(number="224AB-003")]},
            "别名_0",
            2,
        ),
        # 与 DMM 一览同号也算.
        (["系列 MGS"], {"系列 MGS_0": [SeriesWork(number="AB-002")]}, "系列 MGS_0", 1),
        # 候选都对不上: 不记键.
        (["系列 MGS"], {"系列 MGS_0": [SeriesWork(number="ZZ-001")]}, None, 1),
        # 本地影片一部 MGStage 快照都没有: 不去 MGStage 找.
        ([], {}, None, 0),
    ],
)
async def test_key_resolution(
    repo: Repository, raw_names: list[str], listings: dict[str, list[SeriesWork]], key: str | None, probes: int
) -> None:
    catalog_id = await _catalog(repo, raw_names)
    source = _source(dict(listings))

    merged, failed = await _refresh(repo, source, catalog_id)

    catalog = await repo.get_series_catalog(catalog_id)
    assert catalog is not None and catalog.mgstage_series == key
    assert source.mgstage_works.await_count == probes
    assert (merged, failed) == ((1 if key else 0), 0)


@pytest.mark.asyncio(loop_scope="function")
async def test_stored_key_is_reused_and_only_mgstage_works_get_details(repo: Repository) -> None:
    """认下的键直接用; 只在 MGStage 有的作品取详情补发售日 (配信开始日优先) 与片长, 两站都有的不取."""
    catalog_id = await _catalog(repo, ["系列 MGS"])
    listing = [SeriesWork(number="224AB-001", title="MGS 标题"), SeriesWork(number="224CD-001")]
    source = _source({"系列 MGS_0": listing})
    await _refresh(repo, source, catalog_id)
    await _refresh(repo, source, catalog_id)

    assert [c.args[0] for c in source.mgstage_works.await_args_list] == ["系列 MGS_0", "系列 MGS_0"]
    source.mgstage_detail.assert_awaited_once_with("224CD-001")  # 第二次已有发售日, 不再取
    rows = {w.number: w for w in await repo.list_series_catalog_works(catalog_id)}
    assert (rows["CD-001"].release, rows["CD-001"].runtime_mins, rows["CD-001"].listed_on) == (
        "2021-04-01",
        95,
        {"mgstage": True},
    )
    assert (rows["AB-001"].title, rows["AB-001"].listed_on) == ("作品一", {"dmm": True, "mgstage": True})


@pytest.mark.asyncio(loop_scope="function")
@pytest.mark.parametrize(
    ("second", "failed", "listed"),
    [
        # 认下过的键这次一部都没有: 多半是站点临时异常, 不把 MGStage 的作品标成下架.
        ([], 0, {"mgstage": True}),
        # 请求失败: 记失败, DMM 部分照常, 标记不动.
        (RequestError("https://www.mgstage.com/search", "timeout"), 1, {"mgstage": True}),
        ([SeriesWork(number="224AB-001")], 0, {"mgstage": False}),
    ],
)
async def test_empty_or_failed_listing_keeps_marks(
    repo: Repository, second: list[SeriesWork] | Exception, failed: int, listed: dict[str, bool]
) -> None:
    catalog_id = await _catalog(repo, ["系列 MGS"])
    await _refresh(
        repo, _source({"系列 MGS_0": [SeriesWork(number="224AB-001"), SeriesWork(number="CD-001")]}), catalog_id
    )

    _, got_failed = await _refresh(repo, _source({"系列 MGS_0": second}), catalog_id)

    assert got_failed == failed
    rows = {w.number: w for w in await repo.list_series_catalog_works(catalog_id)}
    assert rows["CD-001"].listed_on == listed
    assert rows["AB-002"].listed_on == {"dmm": True}  # DMM 部分照常刷新
    catalog = await repo.get_series_catalog(catalog_id)
    assert catalog is not None and catalog.refresh_error is None


@pytest.mark.asyncio(loop_scope="function")
async def test_no_mgstage_crawler_skips(repo: Repository) -> None:
    catalog_id = await _catalog(repo, ["系列 MGS"])
    source = _source({"系列 MGS_0": [SeriesWork(number="AB-001")]})
    source.has_mgstage = False

    assert await _refresh(repo, source, catalog_id) == (0, 0)
    source.mgstage_works.assert_not_awaited()


@pytest.mark.asyncio(loop_scope="function")
@pytest.mark.parametrize(
    "listing",
    [
        # 特典版排在前面或后面, 补发售日都取普通商品的详情页, 两条合成一部.
        [SeriesWork(number="107CD-001V", title="【特典版】t"), SeriesWork(number="107CD-001", title="t")],
        [SeriesWork(number="107CD-001", title="t"), SeriesWork(number="107CD-001V", title="【特典版】t")],
    ],
)
async def test_store_code_and_tail_fold_into_the_plain_number(repo: Repository, listing: list[SeriesWork]) -> None:
    """门店码加特典尾巴的一览番号 (``107XX-001V``) 去掉门店码与尾巴, 也用来认系列名."""
    catalog_id = await _catalog(repo, ["系列 MGS"])
    source = _source({"系列 MGS_0": [SeriesWork(number="107AB-001V"), *listing]})

    merged, _ = await _refresh(repo, source, catalog_id)

    assert merged == 1
    source.mgstage_detail.assert_awaited_once_with("107CD-001")
    numbers = sorted(w.number for w in await repo.list_series_catalog_works(catalog_id))
    assert numbers == ["AB-001", "AB-002", "CD-001"]


class _Images:
    """图片缓存替身: 记下下图顺序与各番号前缀同时在下的最多几部."""

    def __init__(self) -> None:
        self.order: list[str] = []
        self.active: dict[str, int] = {}
        self.peak: dict[str, int] = {}

    async def fill(self, work: SeriesWork, *, pause: object = None) -> None:
        prefix = work.number.split("-")[0]
        self.order.append(work.number)
        self.active[prefix] = self.active.get(prefix, 0) + 1
        self.peak[prefix] = max(self.peak.get(prefix, 0), self.active[prefix])
        for _ in range(3):
            await asyncio.sleep(0)
        self.active[prefix] -= 1


@pytest.mark.asyncio(loop_scope="function")
@pytest.mark.parametrize(
    ("mgstage", "peaks"),
    [
        # 默认: DMM 与 MGSTAGE 都多线程.
        (None, {"AB": 2, "CD": 3}),
        # MGSTAGE 关掉多线程: 只在 MGSTAGE 有的作品一部一部下, DMM 一览的照旧.
        (SeriesImageDownload(parallel=False), {"AB": 2, "CD": 1}),
    ],
)
async def test_mgstage_only_works_use_mgstage_pace(
    repo: Repository, mgstage: SeriesImageDownload | None, peaks: dict[str, int]
) -> None:
    """DMM 一览的作品先按 DMM 的节奏下完, 只在 MGSTAGE 有的作品再按 MGSTAGE 的节奏下."""
    catalog_id = await _catalog(repo, ["系列 MGS"])
    listing = [SeriesWork(number="224AB-001"), *(SeriesWork(number=f"224CD-00{n}") for n in (1, 2, 3))]
    source = _source({"系列 MGS_0": listing})
    factory = AsyncMock(spec=CrawlerFactory)
    factory.get_series_source.return_value = source
    config = SeriesCatalogConfig() if mgstage is None else SeriesCatalogConfig(image_download={"mgstage": mgstage})
    images = _Images()
    handler = SeriesRefreshHandler(repo, factory, images, pacing=lambda: config)  # type: ignore[arg-type]  # ty: ignore[invalid-argument-type]

    result = await handler.handle(SeriesRefreshPayload(catalog_id=catalog_id))

    assert result.success
    assert sorted(images.order[:2]) == ["AB-001", "AB-002"] and len(images.order) == 5
    assert sorted(images.order[2:]) == ["CD-001", "CD-002", "CD-003"]
    assert images.peak == peaks
