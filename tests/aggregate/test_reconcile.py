"""旧 NFO 与网上聚合结果的规则层比对."""

import pytest

from amane.aggregate.models import AggregatedMetadata
from amane.aggregate.reconcile import FieldValue, Verdict, compare_field, reconcile
from amane.crawlers.models import FilmActor, MediaMetadata
from amane.enums import MetadataField

F = MetadataField


@pytest.mark.parametrize(
    ("field", "nfo", "online", "verdict", "resolved"),
    [
        (F.TITLE, None, None, Verdict.EMPTY, None),
        (F.TITLE, "标题", None, Verdict.NFO_ONLY, "标题"),
        (F.TITLE, None, "タイトル", Verdict.ONLINE_ONLY, "タイトル"),
        # 全半角 / 大小写 / 空白 / 标点差异不算冲突; 一致时取网上写法.
        (F.TITLE, "ＡＢＣ 標題！", "abc標題!", Verdict.AGREE, "abc標題!"),
        (F.TITLE, "中文标题", "日本語タイトル", Verdict.CONFLICT, None),
        (F.RUNTIME, 120, 118, Verdict.AGREE, 118),
        (F.RUNTIME, 120, 117, Verdict.CONFLICT, None),
        (F.RELEASE, "2021-03-05", "2021-03-06", Verdict.CONFLICT, None),
        # 列表按集合比较, 顺序不同不算冲突.
        (F.ACTORS, ["甲", "乙"], ["乙", "甲"], Verdict.AGREE, ["乙", "甲"]),
        (F.TAGS, ["巨乳"], ["巨乳", "单体作品"], Verdict.CONFLICT, None),
    ],
)
def test_compare_field(
    field: MetadataField,
    nfo: FieldValue | None,
    online: FieldValue | None,
    verdict: Verdict,
    resolved: FieldValue | None,
) -> None:
    result = compare_field(field, nfo, online)
    assert result.verdict is verdict
    assert result.resolved == resolved


def test_reconcile_without_online_takes_nfo() -> None:
    """网上一个来源都没有结果: 全部字段取 NFO, 空白值视为没有."""
    nfo = MediaMetadata(number="ABC-123", title="标题", studio="  ", tags=["", "巨乳"], runtime=90)
    by_field = {c.field: c for c in reconcile(nfo, None)}
    assert by_field[F.TITLE].verdict is Verdict.NFO_ONLY
    assert by_field[F.STUDIO].verdict is Verdict.EMPTY
    assert by_field[F.TAGS].resolved == ["巨乳"]
    assert by_field[F.RUNTIME].resolved == 90
    assert all(c.verdict in (Verdict.NFO_ONLY, Verdict.EMPTY) for c in by_field.values())
    # 图片与评分不参与比对.
    assert F.POSTER_URLS not in by_field
    assert F.SCORE not in by_field


def test_reconcile_attaches_per_site_evidence() -> None:
    nfo = MediaMetadata(number="ABC-123", title="中文标题", actors=[FilmActor(name="甲")], release="2021-03-05")
    online = AggregatedMetadata(number="ABC-123", title="日本語", actors=[FilmActor(name="甲")], release="2021-03-05")
    sites = {
        "dmm": MediaMetadata(number="ABC-123", title="日本語"),
        "javdb": MediaMetadata(number="ABC-123", title="日本語 別版", release="2021-03-05"),
        "empty": MediaMetadata(number="ABC-123"),
    }
    by_field = {c.field: c for c in reconcile(nfo, online, sites)}

    title = by_field[F.TITLE]
    assert title.verdict is Verdict.CONFLICT
    assert title.evidence == {"dmm": "日本語", "javdb": "日本語 別版"}
    assert by_field[F.ACTORS].verdict is Verdict.AGREE
    assert by_field[F.RELEASE].evidence == {"javdb": "2021-03-05"}
    assert by_field[F.PLOT].verdict is Verdict.EMPTY
