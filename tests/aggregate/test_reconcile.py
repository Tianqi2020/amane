"""旧 NFO 与网上聚合结果的规则层比对."""

import pytest

from amane.aggregate.models import AggregatedMetadata
from amane.aggregate.reconcile import (
    DifferenceReason,
    FieldValue,
    Verdict,
    assess_difference,
    compare_field,
    compare_release,
    reconcile,
)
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


# --- 差别很大 ---


def _cmps(**fields: tuple[FieldValue | None, FieldValue | None]) -> list:
    return [compare_field(MetadataField(name), nfo, online) for name, (nfo, online) in fields.items()]


R = DifferenceReason


@pytest.mark.parametrize(
    ("fields", "file_seconds", "reasons"),
    [
        # 标题不一致不计.
        ({"title": ("中文标题", "日本語タイトル")}, None, []),
        # 没有网上数据 / 只有一边有值: 不算.
        ({"actors": (["甲"], None), "release": ("2020-01-01", None)}, None, []),
        # 演员两边非空且无交集.
        ({"actors": (["甲", "乙"], ["丙"])}, None, [R.ACTORS_DISJOINT]),
        # 有交集 (含全半角归一后) 不算.
        ({"actors": (["甲", "ＡＢＣ"], ["abc", "丙"])}, None, []),
        # 一边为空不算.
        ({"actors": ([], ["丙"])}, None, []),
        # 日期 / 时长 / 片商三项里只有一项冲突: 不算.
        ({"release": ("2020-01-01", "2021-01-01")}, None, []),
        ({"runtime": (100, 130)}, None, []),
        ({"studio": ("甲社", "乙社"), "publisher": ("甲发", "乙发")}, None, []),
        # 两项冲突.
        ({"release": ("2020-01-01", "2021-01-01"), "runtime": (100, 130)}, None, [R.MULTIPLE_FIELDS]),
        ({"release": ("2020-01-01", "2021-01-01"), "studio": ("甲社", "乙社")}, None, [R.MULTIPLE_FIELDS]),
        ({"runtime": (100, 130), "publisher": ("甲发", "乙发")}, None, [R.MULTIPLE_FIELDS]),
        # 片商与发行商合并为一项: NFO 的片商等于网上的发行商 (写法互换) 就不冲突.
        (
            {"release": ("2020-01-01", "2021-01-01"), "studio": ("甲社", "乙社"), "publisher": ("乙社", "甲社")},
            None,
            [],
        ),
        # 日期写法差异、时长相差在容差内不算冲突.
        ({"release": ("2020-01-01", "2020/01/01"), "runtime": (100, 101)}, None, []),
        # 文件时长站在 NFO 一边: 与网上差 >5 分钟、与 NFO 差 <=5 分钟.
        ({"runtime": (100, 130)}, 100 * 60, [R.FILE_RUNTIME]),
        ({"runtime": (100, 130)}, 104 * 60, [R.FILE_RUNTIME]),
        # 文件时长与网上相近, 或两边都不近, 或与 NFO 差 >5 分钟: 不算.
        ({"runtime": (100, 130)}, 129 * 60, []),
        ({"runtime": (100, 130)}, 115 * 60, []),
        ({"runtime": (100, 130)}, 94 * 60, []),
        # 文件时长未知, 或一边没有时长: 不算.
        ({"runtime": (100, 130)}, None, []),
        ({"runtime": (None, 130)}, 100 * 60, []),
        ({"runtime": (100, None)}, 100 * 60, []),
        # 多条规则同时命中.
        (
            {"actors": (["甲"], ["乙"]), "release": ("2020-01-01", "2021-01-01"), "runtime": (100, 130)},
            100 * 60,
            [R.ACTORS_DISJOINT, R.MULTIPLE_FIELDS, R.FILE_RUNTIME],
        ),
    ],
)
def test_assess_difference(
    fields: dict[str, tuple[FieldValue | None, FieldValue | None]], file_seconds: float | None, reasons: list
) -> None:
    result = assess_difference(_cmps(**fields), file_seconds)
    assert list(result.reasons) == reasons
    assert result.large is bool(reasons)


def test_assess_difference_reports_conflicting_fields() -> None:
    result = assess_difference(_cmps(release=("2020-01-01", "2021-01-01"), runtime=(100, 130)))
    assert set(result.conflicting_fields) == {MetadataField.RELEASE, MetadataField.RUNTIME}


# --- 发行日期: 按规则定值, 不进大模型 ---


def _online(
    release: str | None = None, release_physical: str | None = None, release_digital: str | None = None
) -> AggregatedMetadata:
    return AggregatedMetadata(
        number="ABC-123", release=release, release_physical=release_physical, release_digital=release_digital
    )


@pytest.mark.parametrize(
    ("desc", "nfo", "online", "verdict", "resolved"),
    [
        (
            "等于实体日",
            "2025-07-24",
            _online(release="2025-07-24", release_physical="2025-07-24", release_digital="2025-06-17"),
            Verdict.AGREE,
            "2025-07-24",
        ),
        (
            "等于配信日也算一致, 取网上 release (实体优先)",
            "2025-06-17",
            _online(release="2025-07-24", release_physical="2025-07-24", release_digital="2025-06-17"),
            Verdict.AGREE,
            "2025-07-24",
        ),
        (
            "写法差异不算不同",
            "2025/07/24",
            _online(release="2025-07-24", release_physical="2025-07-24"),
            Verdict.AGREE,
            "2025-07-24",
        ),
        (
            "都不等且网上有实体日: 用实体日",
            "2024-01-01",
            _online(release="2025-07-24", release_physical="2025-07-24", release_digital="2025-06-17"),
            Verdict.RULED,
            "2025-07-24",
        ),
        (
            "都不等且网上只有配信日: 沿用 NFO",
            "2024-01-01",
            _online(release="2025-06-17", release_digital="2025-06-17"),
            Verdict.RULED,
            "2024-01-01",
        ),
        (
            "网上没声明种类的日期: 不等也沿用 NFO",
            "2024-01-01",
            _online(release="2025-06-17"),
            Verdict.RULED,
            "2024-01-01",
        ),
        (
            "NFO 没有: 取网上",
            None,
            _online(release="2025-07-24", release_physical="2025-07-24"),
            Verdict.ONLINE_ONLY,
            "2025-07-24",
        ),
        ("网上没有: 取 NFO", "2024-01-01", _online(), Verdict.NFO_ONLY, "2024-01-01"),
        ("两边都没有", None, _online(), Verdict.EMPTY, None),
    ],
)
def test_compare_release_rules(
    desc: str, nfo: str | None, online: AggregatedMetadata, verdict: Verdict, resolved: str | None
) -> None:
    result = compare_release(nfo, online)
    assert result.verdict is verdict, desc
    assert result.resolved == resolved, desc


def test_reconcile_release_is_ruled_not_conflict() -> None:
    nfo = MediaMetadata(number="ABC-123", release="2024-01-01")
    online = _online(release="2025-07-24", release_physical="2025-07-24", release_digital="2025-06-17")
    by_field = {c.field: c for c in reconcile(nfo, online)}
    assert by_field[F.RELEASE].verdict is Verdict.RULED
    # 离线 (online=None) 时照旧取 NFO.
    assert {c.field: c for c in reconcile(nfo, None)}[F.RELEASE].verdict is Verdict.NFO_ONLY


def test_ruled_release_counts_as_conflict_in_identity_assessment() -> None:
    """日期与网上实体日 / 配信日都不等才算冲突; 等于任一就不算."""
    runtime = compare_field(F.RUNTIME, 100, 130)
    online = _online(release="2025-07-24", release_physical="2025-07-24", release_digital="2025-06-17")
    far = compare_release("2020-01-01", online)
    near = compare_release("2025-06-17", online)
    assert assess_difference([far, runtime]).reasons == (R.MULTIPLE_FIELDS,)
    assert assess_difference([near, runtime]).reasons == ()


def test_dvd_date_vs_digital_only_is_explainable_not_conflict() -> None:
    """NFO 是 DVD 日、网上只有配信日: 日期不同但可解释, 不计入身份差异; 网上有实体日且不符才计入."""
    runtime = compare_field(F.RUNTIME, 100, 130)
    digital_only = _online(release="2025-06-17", release_digital="2025-06-17")
    explained = compare_release("2025-07-24", digital_only)  # 相差 37 天
    assert explained.verdict is Verdict.RULED
    assert assess_difference([explained, runtime]).reasons == ()
    with_physical = _online(release="2025-07-24", release_physical="2025-07-24", release_digital="2025-06-17")
    real_conflict = compare_release("2020-01-01", with_physical)
    assert assess_difference([real_conflict, runtime]).conflicting_fields == (F.RELEASE, F.RUNTIME)


def test_digital_only_date_far_from_nfo_still_conflicts() -> None:
    """只有配信日时, NFO 日期与之相差好几年 (DVD 日不可能差这么多) 照常计入冲突."""
    runtime = compare_field(F.RUNTIME, 100, 130)
    digital_only = _online(release="2025-06-17", release_digital="2025-06-17")
    far = compare_release("2011-03-01", digital_only)
    assert far.verdict is Verdict.RULED
    assert assess_difference([far, runtime]).conflicting_fields == (F.RELEASE, F.RUNTIME)
    edge = compare_release("2024-12-19", digital_only)  # 180 天
    assert assess_difference([edge, runtime]).reasons == ()
