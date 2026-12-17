"""(fork) 厂牌 / 片商 / 系列: 聚合结果里没有、但身份通过的站快照有值时取快照, 不取旧 NFO; avbase 允许补厂牌."""

import pytest

from amane.aggregate.models import AggregatedMetadata
from amane.aggregate.reconcile import Verdict, reconcile
from amane.crawlers.models import MediaMetadata, SearchQuery
from amane.crawlers.sites.avbase import AvbaseCrawler
from amane.enums import MetadataField
from amane.handlers.legacy_nfo import apply_import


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
    apply_import(meta, comparisons, {}, min_confidence=0.5)
    assert meta.publisher == "網上のレーベル"
    assert meta.field_sources[str(MetadataField.PUBLISHER)] == "avbase"


def test_label_falls_back_to_the_old_nfo_only_when_no_site_has_it() -> None:
    nfo = MediaMetadata(number="X-1", publisher="旧NFOのレーベル")
    comparisons = reconcile(nfo, AggregatedMetadata(number="X-1"), {})
    assert {c.field: c for c in comparisons}[MetadataField.PUBLISHER].verdict is Verdict.NFO_ONLY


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
    assert by_field[MetadataField.SERIES].verdict is Verdict.EMPTY  # 重制版系列名不当系列, 不拿旧 NFO 顶
    # 没有任何站被允许 (或没给 fill_sites): 留空.
    by_field = {c.field: c for c in reconcile(nfo, online, site_results, fill_sites={"publisher": []})}
    assert by_field[MetadataField.PUBLISHER].verdict is Verdict.EMPTY


@pytest.mark.asyncio
async def test_engine_lists_only_chain_sites_with_a_usable_value() -> None:
    """聚合结果的 evidence_fill_sites: 字段链上、值不是重制版系列名的站; 不在字段链 (黑名单剔除) 的站不列."""
    from collections import defaultdict

    from amane.aggregate import aggregate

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
