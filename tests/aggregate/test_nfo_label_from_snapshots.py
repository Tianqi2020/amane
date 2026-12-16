"""(fork) 厂牌 / 片商 / 系列: 聚合结果里没有、但身份通过的站快照有值时取快照, 不取旧 NFO; avbase 允许补厂牌."""

from amane.aggregate.models import AggregatedMetadata
from amane.aggregate.reconcile import Verdict, reconcile
from amane.crawlers.models import MediaMetadata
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
    comparisons = reconcile(nfo, online, site_results)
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
