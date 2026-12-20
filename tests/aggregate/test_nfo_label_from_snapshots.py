"""(fork) 厂牌 / 片商 / 系列: 聚合结果里没有、但身份通过的站快照有值时取快照, 不取旧 NFO; avbase 允许补厂牌."""

from collections import defaultdict

import pytest

from amane.aggregate import aggregate
from amane.aggregate.models import AggregatedMetadata
from amane.aggregate.reconcile import Verdict, reconcile
from amane.crawlers.models import MediaMetadata, SearchQuery
from amane.crawlers.sites.avbase import AvbaseCrawler
from amane.enums import MetadataField, SiteName
from amane.handlers.legacy_nfo import NFO_SOURCE, fill_missing
from tests.aggregate.test_engine import MockCrawler


def test_avbase_may_rescue_the_label() -> None:
    fields = AvbaseCrawler.profile().rescue_fields
    assert fields is not None
    assert MetadataField.PUBLISHER in fields and MetadataField.ACTORS in fields


def test_label_taken_from_a_passing_snapshot_before_the_old_nfo() -> None:
    nfo = MediaMetadata(number="X-1", publisher="旧NFOのレーベル")
    online = AggregatedMetadata(number="X-1")
    site_results = {"avbase": MediaMetadata(number="X-1", publisher="網上のレーベル")}
    comparisons = reconcile(nfo, online, site_results, fill_sites={"publisher": ["avbase"]})
    by_field = {c.field: c for c in comparisons}
    assert by_field[MetadataField.PUBLISHER].verdict is Verdict.ONLINE_ONLY
    meta = AggregatedMetadata(number="X-1")
    fill_missing(meta, comparisons)
    assert meta.publisher == "網上のレーベル"
    assert meta.field_sources[str(MetadataField.PUBLISHER)] == "avbase"


@pytest.mark.parametrize(
    ("online", "field", "expected"),
    [
        # 网上有这部片、厂牌 / 导演空着: 页面上空着就是没有, 不拿旧 NFO 补
        (AggregatedMetadata(number="X-1"), MetadataField.PUBLISHER, Verdict.EMPTY),
        (AggregatedMetadata(number="X-1"), MetadataField.DIRECTORS, Verdict.EMPTY),
        # 其余字段同样不拿旧 NFO 补 (用户 12-19: 有网上来源时旧 NFO 一律不供值, VDD-001 的机翻简介)
        (AggregatedMetadata(number="X-1"), MetadataField.PLOT, Verdict.EMPTY),
        (AggregatedMetadata(number="X-1"), MetadataField.TITLE, Verdict.EMPTY),
        # 网上有值: 以网上为准, 照常比对
        (AggregatedMetadata(number="X-1", publisher="網上"), MetadataField.PUBLISHER, Verdict.CONFLICT),
        (AggregatedMetadata(number="X-1", directors=["旧NFO監督"]), MetadataField.DIRECTORS, Verdict.AGREE),
        # 网上一个来源都没有: 旧 NFO 兜底
        (None, MetadataField.PUBLISHER, Verdict.NFO_ONLY),
        (None, MetadataField.DIRECTORS, Verdict.NFO_ONLY),
    ],
)
def test_old_nfo_fills_label_and_director_only_when_no_site_has_the_film(
    online: AggregatedMetadata | None, field: MetadataField, expected: Verdict
) -> None:
    nfo = MediaMetadata(number="X-1", publisher="旧NFOのレーベル", directors=["旧NFO監督"], plot="旧NFOの説明")
    comparisons = reconcile(nfo, online, {})
    by_field = {c.field: c for c in comparisons}
    assert by_field[field].verdict is expected
    meta = AggregatedMetadata(number="X-1")
    fill_missing(meta, comparisons)
    assert (meta.field_sources.get(str(field)) == NFO_SOURCE) is (expected is Verdict.NFO_ONLY)


def test_evidence_fill_only_from_allowed_chain_sites() -> None:
    """证据补位只取字段链上没被排除 / held / 降级 / 拉黑的站 (fill_sites); 不在其中的站有值也不取, 留空而不是拿旧 NFO 顶."""
    nfo = MediaMetadata(number="X-1", publisher="旧NFOのレーベル", series="旧系列")
    online = AggregatedMetadata(number="X-1")
    site_results = {
        "held_site": MediaMetadata(number="X-1", publisher="held の値", series="AIリマスター（片商）"),
        "javdb": MediaMetadata(number="X-1", publisher="javdb の値", series="AIリマスター（片商）"),
    }
    by_field = {
        c.field: c
        for c in reconcile(nfo, online, site_results, fill_sites={"publisher": ["javdb"], "series": ["javdb"]})
    }
    assert by_field[MetadataField.PUBLISHER].online_source == "javdb"
    assert MetadataField.SERIES not in by_field  # 系列不取旧 NFO 的值 (NFO_NEVER_FIELDS), 根本不比对
    # 没有任何站被允许 (或没给 fill_sites): 留空.
    by_field = {c.field: c for c in reconcile(nfo, online, site_results, fill_sites={"publisher": []})}
    assert by_field[MetadataField.PUBLISHER].verdict is Verdict.EMPTY


@pytest.mark.asyncio
async def test_engine_lists_only_chain_sites_with_a_usable_value() -> None:
    """聚合结果的 evidence_fill_sites: 字段链上、值不是重制版系列名的站; 不在字段链 (黑名单剔除) 的站不列."""

    class _C:
        def __init__(self, meta: MediaMetadata) -> None:
            self.meta = meta

        async def fetch(self, query, options=None) -> MediaMetadata | None:
            return self.meta

    priority = defaultdict(lambda: ["dmm", "javdb", "javbus"])
    priority[MetadataField.SERIES] = ["dmm", "javdb"]  # javbus 被拉黑 / 不在系列字段链上
    crawlers = {
        "dmm": _C(MediaMetadata(number="X-1", title="t", series="AIリマスター（片商）")),
        "javdb": _C(MediaMetadata(number="X-1", title="t", series="正規系列", studio="S")),
        "javbus": _C(MediaMetadata(number="X-1", title="t", series="別系列")),
    }
    result = await aggregate(SearchQuery("X-1"), crawlers, priority)
    assert result.evidence_fill_sites["series"] == ["javdb"]
    assert result.evidence_fill_sites["studio"] == ["javdb"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("dmm", "field", "expected"),
    [
        # 网上有这部片、页面上厂牌 / 导演空着: 字段链末位的旧 NFO 不补
        (MediaMetadata(number="X-1", title="t"), "publisher", None),
        (MediaMetadata(number="X-1", title="t"), "directors", []),
        # 别的字段同样不取旧 NFO (有网上来源时旧 NFO 一律不供值)
        (MediaMetadata(number="X-1", title="t"), "plot", None),
        # 网上没有这部片: 旧 NFO 单站兜底
        (None, "publisher", "旧NFOのレーベル"),
        (None, "directors", ["旧NFO監督"]),
    ],
)
async def test_engine_skips_local_nfo_label_and_director_when_web_has_the_film(
    dmm: MediaMetadata | None, field: str, expected: object
) -> None:
    nfo = MediaMetadata(
        number="X-1", title="t", publisher="旧NFOのレーベル", directors=["旧NFO監督"], plot="旧NFOの説明"
    )
    routes = defaultdict(lambda: [SiteName.DMM, SiteName.LOCAL_NFO])
    crawlers = {str(SiteName.DMM): MockCrawler(dmm), str(SiteName.LOCAL_NFO): MockCrawler(nfo)}
    result = await aggregate(SearchQuery("X-1"), crawlers, routes)
    assert getattr(result.metadata, field) in ((expected, "") if expected is None else (expected,))
