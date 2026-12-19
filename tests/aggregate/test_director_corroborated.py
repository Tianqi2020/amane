"""(fork) 导演: 多个独立站一致给出的名字不当占位值; 旧 NFO 只补网上没有的值, 且不拿别片快照里的值、空值不记来源."""

from amane.aggregate.engine import _corroborated_directors, _sanitize_aggregated_lists
from amane.aggregate.models import AggregatedMetadata
from amane.aggregate.reconcile import FieldComparison, Verdict, reconcile
from amane.crawlers.models import MediaMetadata
from amane.enums import MetadataField
from amane.handlers.legacy_nfo import fill_from_nfo


def _meta(name: str, **kw: object) -> MediaMetadata:
    return MediaMetadata(number="X-1", directors=[name], **kw)  # type: ignore[arg-type]


def test_director_named_like_the_label_is_kept_when_two_independent_sites_agree() -> None:
    usable = {"dmm": _meta("溜池ゴロー"), "javdb": _meta("溜池ゴロー"), "javbus": _meta("溜池ゴロー")}
    agreed = _corroborated_directors(usable)
    meta = AggregatedMetadata(number="X-1", studio="溜池ゴロー", directors=["溜池ゴロー"])
    _sanitize_aggregated_lists(meta, agreed)
    assert meta.directors == ["溜池ゴロー"]


def test_dmm_and_r18dev_count_as_one_site_so_same_name_as_label_is_still_a_placeholder() -> None:
    usable = {"dmm": _meta("ヘンリー塚本"), "r18dev:ja": _meta("ヘンリー塚本")}
    meta = AggregatedMetadata(number="X-1", series="ヘンリー塚本", directors=["ヘンリー塚本"])
    _sanitize_aggregated_lists(meta, _corroborated_directors(usable))
    assert meta.directors == []


def test_pure_placeholders_are_dropped_even_when_corroborated() -> None:
    meta = AggregatedMetadata(number="X-1", directors=["----", "監督不明"])
    _sanitize_aggregated_lists(meta, frozenset({"監督不明"}))
    assert meta.directors == []


def test_nfo_director_that_is_all_placeholder_leaves_no_source() -> None:
    meta = AggregatedMetadata(number="X-1", studio="某社")
    c = FieldComparison(field=MetadataField.DIRECTORS, verdict=Verdict.NFO_ONLY, nfo=["某社", "----"], online=None)
    fill_from_nfo(meta, c)
    assert meta.directors == []
    assert str(MetadataField.DIRECTORS) not in meta.field_sources


def test_nfo_value_equal_to_other_film_snapshot_is_not_used_to_fill() -> None:
    nfo = MediaMetadata(number="X-1", publisher="別の片のレーベル")
    online = AggregatedMetadata(number="X-1")
    other = {"javdb": MediaMetadata(number="X-1", publisher="別の片のレーベル")}
    by_field = {c.field: c for c in reconcile(nfo, online, None, other)}
    assert by_field[MetadataField.PUBLISHER].verdict is Verdict.EMPTY
    by_field = {c.field: c for c in reconcile(nfo, None, None, other)}  # 网上一个来源都没有: 才轮到旧 NFO 兜底
    assert by_field[MetadataField.PUBLISHER].verdict is Verdict.EMPTY
    by_field = {c.field: c for c in reconcile(nfo, None)}
    assert by_field[MetadataField.PUBLISHER].verdict is Verdict.NFO_ONLY
