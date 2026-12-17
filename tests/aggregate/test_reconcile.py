"""旧 NFO 与网上聚合结果的规则层比对."""

import pytest

from amane.aggregate.models import AggregatedMetadata
from amane.aggregate.reconcile import (
    RECONCILE_FIELDS,
    DifferenceReason,
    FieldComparison,
    FieldValue,
    OrderRule,
    Verdict,
    assess_difference,
    compare_field,
    compare_release,
    reconcile,
)
from amane.config.manager import ORDERABLE_FIELDS
from amane.crawlers.models import FileDuration, FilmActor, MediaMetadata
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
            "都不等且网上只有配信日: 取网上 (旧 NFO 不是依据, 不再沿用)",
            "2024-01-01",
            _online(release="2025-06-17", release_digital="2025-06-17"),
            Verdict.RULED,
            "2025-06-17",
        ),
        (
            "网上没声明种类的日期: 不等也取网上",
            "2024-01-01",
            _online(release="2025-06-17"),
            Verdict.RULED,
            "2025-06-17",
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


@pytest.mark.parametrize(
    ("nfo", "online", "review"),
    [
        ("2024-01-01", _online(release="2025-07-24", release_physical="2025-07-24"), True),  # 相差一年以上: 转人工审
        ("2025-01-01", _online(release="2025-07-24", release_physical="2025-07-24"), False),  # 半年内: 只按网上定值
        ("2011-03-01", _online(release="2013-06-17", release_digital="2013-06-17"), True),  # 只有配信日也一样
    ],
)
def test_release_far_from_nfo_goes_to_review_not_nfo(nfo: str, online: AggregatedMetadata, review: bool) -> None:
    """旧 NFO 的日期与网上结论相差一年以上: 值取网上, 另转人工审; 任何情形都不沿用旧 NFO."""
    result = compare_release(nfo, online)
    assert result.verdict is Verdict.RULED
    assert result.decided == online.release
    assert result.needs_review is review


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


# --- 按来源顺序定值 ---


def _order(*fields: MetadataField, route: tuple[str, ...]) -> OrderRule:
    return OrderRule(frozenset(fields), route)


def _online_title(title: str = "日本語", source: str | None = "dmm", **extra: object) -> AggregatedMetadata:
    meta = AggregatedMetadata(number="ABC-123", title=title, **extra)  # type: ignore[arg-type]
    if source is not None:
        meta.field_sources[str(F.TITLE)] = source
    return meta


def _title_cmp(online: AggregatedMetadata, order: OrderRule | None) -> FieldComparison:
    nfo = MediaMetadata(number="ABC-123", title="中文标题")
    return {c.field: c for c in reconcile(nfo, online, None, order)}[F.TITLE]


@pytest.mark.parametrize(
    ("route", "source", "decided", "rule"),
    [
        # 网上来源排在旧 NFO 之前: 取网上值.
        (("dmm", "javdb", "local_nfo"), "dmm", "日本語", "按来源顺序: dmm 排在旧 NFO 之前"),
        # 旧 NFO 排在中间: 排在它之前的网上来源胜, 之后的 NFO 胜.
        (("dmm", "local_nfo", "javdb"), "dmm", "日本語", "按来源顺序: dmm 排在旧 NFO 之前"),
        (("dmm", "local_nfo", "javdb"), "javdb", "中文标题", "按来源顺序: 旧 NFO 排在 javdb 之前"),
        # 语言后缀不影响排位.
        (("dmm", "javdb", "local_nfo"), "javdb:zh_cn", "日本語", "按来源顺序: javdb 排在旧 NFO 之前"),
        (("local_nfo", "javdb"), "javdb:zh_cn", "中文标题", "按来源顺序: 旧 NFO 排在 javdb 之前"),
        # route 里没有 local_nfo: 旧 NFO 排最后, 网上永远在它之前.
        (("dmm", "javdb"), "javdb", "日本語", "按来源顺序: javdb 排在旧 NFO 之前"),
        # 网上来源不在 route (插件等): 排在 route 之后; 旧 NFO 在 route 里则 NFO 胜.
        (("dmm", "local_nfo"), "plugin.x", "中文标题", "按来源顺序: 旧 NFO 排在 plugin.x 之前"),
        # 两者都不在 route: 网上来源仍排在不在 route 的旧 NFO 之前.
        (("dmm", "javdb"), "plugin.x", "日本語", "按来源顺序: plugin.x 排在旧 NFO 之前"),
        # 空 route: 旧 NFO 不在其中, 取网上值.
        ((), "dmm", "日本語", "按来源顺序: dmm 排在旧 NFO 之前"),
        # 没有来源记录: 排在 route 之后, route 里有旧 NFO 时 NFO 胜.
        (("dmm", "local_nfo"), None, "中文标题", "按来源顺序: 旧 NFO 排在 网上来源 之前"),
    ],
)
def test_order_rule_decides_conflict(route: tuple[str, ...], source: str | None, decided: str, rule: str) -> None:
    result = _title_cmp(_online_title(source=source), _order(F.TITLE, route=route))
    assert result.verdict is Verdict.RULED
    assert result.decided == decided
    assert result.resolved == decided
    assert result.rule == rule
    assert (result.nfo, result.online) == ("中文标题", "日本語")


def test_order_rule_leaves_other_cases_alone() -> None:
    """只改 order_fields 里判成冲突的字段; 一致 / 单边有值 / 不在字段列表里的不动; 没给规则时与以前一致."""
    route = ("dmm", "local_nfo")
    nfo = MediaMetadata(number="ABC-123", title="日本語", plot="中文简介", studio="甲社")
    online = AggregatedMetadata(number="ABC-123", title="日本語", plot="日本語あらすじ", runtime=90)
    online.field_sources.update({"title": "dmm", "plot": "dmm"})
    by_field = {c.field: c for c in reconcile(nfo, online, None, _order(F.TITLE, F.RUNTIME, route=route))}
    assert by_field[F.TITLE].verdict is Verdict.AGREE
    assert by_field[F.PLOT].verdict is Verdict.CONFLICT  # 不在 order_fields
    assert by_field[F.STUDIO].verdict is Verdict.NFO_ONLY
    assert by_field[F.RUNTIME].verdict is Verdict.ONLINE_ONLY
    assert {c.field: c for c in reconcile(nfo, online)}[F.PLOT].verdict is Verdict.CONFLICT


def test_order_rule_list_field_takes_one_side_whole() -> None:
    """标签 / 导演整份取一方, 不合并."""
    nfo = MediaMetadata(number="ABC-123", tags=["甲", "乙"], directors=["导甲"])
    online = AggregatedMetadata(number="ABC-123", tags=["乙", "丙"], directors=["导乙"])
    online.field_sources.update({"tags": "javdb", "directors": "dmm"})
    order = _order(F.TAGS, F.DIRECTORS, route=("dmm", "local_nfo", "javdb"))
    by_field = {c.field: c for c in reconcile(nfo, online, None, order)}
    assert by_field[F.TAGS].decided == ["甲", "乙"]
    assert by_field[F.DIRECTORS].decided == ["导乙"]


def test_order_rule_ruled_still_counts_as_identity_conflict() -> None:
    """按顺序定值的字段在「是不是这部片」的判定里仍按冲突计 (发行日期与时长两项冲突)."""
    nfo = MediaMetadata(number="ABC-123", runtime=100, release="2020-01-01")
    online = AggregatedMetadata(number="ABC-123", runtime=130, release="2021-01-01", release_physical="2021-01-01")
    online.field_sources["runtime"] = "dmm"
    comparisons = reconcile(nfo, online, None, _order(F.RUNTIME, route=("dmm", "local_nfo")))
    assert {c.field: c.verdict for c in comparisons}[F.RUNTIME] is Verdict.RULED
    assessment = assess_difference(comparisons)
    assert R.MULTIPLE_FIELDS in assessment.reasons
    assert F.RUNTIME in assessment.conflicting_fields


@pytest.mark.parametrize("bad", [F.RELEASE, F.POSTER_URLS, F.SCORE])
def test_order_rule_rejects_unorderable_fields(bad: MetadataField) -> None:
    with pytest.raises(ValueError, match=f"字段 {bad} 不能按来源顺序定值"):
        OrderRule(frozenset({F.TITLE, bad}), ())


def test_orderable_fields_match_reconcile_fields() -> None:
    assert set(ORDERABLE_FIELDS) == set(RECONCILE_FIELDS) - {F.RELEASE, F.ACTORS}


def test_series_is_never_compared_or_taken_from_legacy_nfo() -> None:
    """系列不取旧 NFO (用户 2026-12-16 定): 网上没有就留空, 旧 NFO 的系列不进比对结果."""
    nfo = MediaMetadata(number="ABC-123", title="标题", series="(自定义)旧文件夹系列")
    assert F.SERIES not in {c.field for c in reconcile(nfo, None)}
    online = AggregatedMetadata(number="ABC-123", title="标题")
    assert F.SERIES not in {c.field for c in reconcile(nfo, online)}


@pytest.mark.parametrize(
    ("desc", "file_minutes", "review", "note"),
    [
        ("文件片长与网上一致: 同一部片, 不转人工", 118, False, "文件片长与网上一致"),
        ("文件片长与网上不符: 身份问题, 日期不另转人工", 142, False, "身份问题"),
        ("没有文件片长: 无从判断, 仍转人工", None, True, ""),
    ],
)
def test_release_gap_review_depends_on_file_runtime(
    desc: str, file_minutes: int | None, review: bool, note: str
) -> None:
    """SHKD-235 / SKSK-003 的情形: 旧 NFO 的日期 (2016 年配信日) 与网上差好几年, 看文件片长而不是只看日期差."""
    online = AggregatedMetadata(number="SHKD-235", release="2005-08-07", release_physical="2005-08-07", runtime=118)
    file = FileDuration(file_minutes * 60.0, 10.0, 5.0) if file_minutes is not None else None
    result = compare_release("2016-02-03", online, file=file)
    assert result.verdict is Verdict.RULED
    assert result.decided == "2005-08-07"  # 值照网上取, 与待审与否无关
    assert result.needs_review is review, desc
    assert note in result.rule


def test_release_gap_without_online_runtime_still_goes_to_review() -> None:
    online = AggregatedMetadata(number="SHKD-235", release="2005-08-07", release_physical="2005-08-07")
    result = compare_release("2016-02-03", online, file=FileDuration(118 * 60.0, 10.0, 5.0))
    assert result.needs_review is True


def test_reconcile_passes_the_file_runtime_to_release() -> None:
    nfo = MediaMetadata(number="SHKD-235", release="2016-02-03")
    online = AggregatedMetadata(number="SHKD-235", release="2005-08-07", release_physical="2005-08-07", runtime=118)
    with_file = {c.field: c for c in reconcile(nfo, online, file=FileDuration(118 * 60.0, 10.0, 5.0))}
    without = {c.field: c for c in reconcile(nfo, online)}
    assert with_file[F.RELEASE].needs_review is False
    assert without[F.RELEASE].needs_review is True
