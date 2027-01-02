"""(fork) 版次: 快照定版次、文件定版次、商品级字段只取同版次快照 (SDMS-491 / KDFE-054 / ABF-164 / SVVRT-052)."""

import pytest

from amane.aggregate.edition_decision import (
    EditionFacts,
    EditionTolerance,
    _typical_runtime,
    conflicting_minutes,
    decide,
    snapshot_kinds,
    special_by_deluxe_title_only,
)
from amane.config.manager import VideoInfoConfig
from amane.crawlers.editions import (
    EditionBasis,
    EditionKind,
    EditionRef,
    cid_edition_kind,
    marker_kind,
    strip_edition_markers,
)
from amane.crawlers.models import MediaMetadata
from amane.crawlers.sites.dmm import DmmCrawler

K = EditionKind


@pytest.mark.parametrize(
    ("runtimes", "expected"),
    [
        ([240, 59], 240),
        ([120, 120, 480], 120),  # 两个一致的短值不会因为一个长值被丢掉
        ([60, 60, 240], 60),
        ([240, 241, 59], 240.5),
        ([120], 120),
    ],
)
def test_typical_runtime_drops_only_values_under_half_the_median(runtimes: list[int], expected: float) -> None:
    assert _typical_runtime(runtimes) == expected


def _snap(title: str, runtime: int = 120, release: str = "2010-05-01", **kw: object) -> MediaMetadata:
    return MediaMetadata(number="X-1", title=title, runtime=runtime, release=release, **kw)  # type: ignore[arg-type]


@pytest.mark.parametrize(
    ("title", "kind"),
    [
        ("【AIリマスター】タイトル", K.REMASTER),
        ("タイトル 4Kリマスター版", K.REMASTER),
        ("【再販】タイトル", K.REISSUE),
        ("タイトル 廉価版", K.REISSUE),
        ("タイトル 特典映像付き特典版", K.SPECIAL),
        ("タイトル＋通販限定特典付き", K.PACKAGING),
        ("タイトル3＋未公開映像DVD付き", K.PACKAGING),  # 随盘附赠 DVD 不是特典版 (ABP-576)
        ("タイトル 特典DVD付き", K.PACKAGING),
        ("タイトル 未公開映像収録", K.SPECIAL),
        ("普通のタイトル", None),
    ],
)
def test_title_markers(title: str, kind: EditionKind | None) -> None:
    assert marker_kind(title) is kind


def test_cid_suffix_kinds_and_marker_stripping() -> None:
    assert cid_edition_kind("1sdms00491ai") is K.REMASTER
    # 再版后缀只是线索, 单凭后缀不判再版 (B10 C2)
    assert cid_edition_kind("7gvg268so") is None and cid_edition_kind("h_1234abc00123rejo") is None
    assert cid_edition_kind("1sdde00733v") is K.SPECIAL
    assert cid_edition_kind("1sdms00491") is None
    assert strip_edition_markers("【AIリマスター】タイトル") == "タイトル"
    assert strip_edition_markers("タイトル＋通販限定特典付き") == "タイトル"


def test_sdms491_original_file_does_not_take_the_remaster_title_or_poster() -> None:
    """文件 640x480 是原版: 标题【AIリマスター】与 1sdms00491ai 的海报所在快照降级, 商品级字段取普通版."""
    remaster = _snap(
        "【AIリマスター】タイトル",
        poster_urls=["https://pics.dmm.co.jp/mono/movie/adult/1sdms00491ai/1sdms00491aips.jpg"],
    )
    snaps = {"dmm": remaster, "javdb": _snap("タイトル"), "r18dev:ja": _snap("タイトル")}
    out = decide(snaps, EditionFacts(seconds=7200, height=480))
    assert out.kinds["dmm"] is K.REMASTER and out.target is K.STANDARD
    assert out.demoted == {"dmm"} and not out.undecided


def test_kdfe054_4k_file_uses_the_remaster() -> None:
    snaps = {
        "dmm": _snap("【AIリマスター】タイトル", release="2021-06-01"),
        "javdb": _snap("タイトル", release="2021-06-01"),
    }
    out = decide(snaps, EditionFacts(seconds=7200, height=2160))
    assert out.target is K.REMASTER and out.demoted == {"javdb"}


def test_old_sd_era_original_with_hd_file_is_remaster() -> None:
    snaps = {"dmm": _snap("【リマスター】タイトル"), "javdb": _snap("タイトル")}
    assert decide(snaps, EditionFacts(seconds=7200, height=1080)).target is K.REMASTER


def test_undecidable_remaster_falls_back_to_standard_and_is_flagged() -> None:
    """原版与重制片长相同、拿不到分辨率: 按普通版取, 记「版次待定」, 不自动选非普通版."""
    snaps = {"dmm": _snap("【AIリマスター】タイトル"), "javdb": _snap("タイトル")}
    out = decide(snaps, EditionFacts(seconds=7200, height=None))
    assert out.target is K.STANDARD and out.undecided and out.demoted == {"dmm"}


def test_abf164_special_file_takes_the_special_product() -> None:
    """文件 157~177 分是 MGS 特典版: 标题、片长等取特典版快照, 不取 DMM 普通版."""
    snaps = {
        "dmm": _snap("タイトル", runtime=120),
        "mgstage": _snap("タイトル 特典映像付き特典版", runtime=170),
        "javdb": _snap("タイトル", runtime=120),
        "r18dev:ja": _snap("タイトル", runtime=120),
    }
    out = decide(snaps, EditionFacts(seconds=170 * 60, height=720))
    assert out.target is K.SPECIAL and out.demoted == {"dmm", "javdb", "r18dev:ja"}


def test_svvrt052_original_file_does_not_take_the_reissue_title() -> None:
    snaps = {"dmm": _snap("【再販】タイトル", runtime=177), "javdb": _snap("タイトル", runtime=177)}
    out = decide(snaps, EditionFacts(seconds=177 * 60, height=480))
    assert out.target is K.STANDARD and out.demoted == {"dmm"}


def test_late_release_and_runtime_outlier_mark_editions_without_markers() -> None:
    snaps = {
        "a": _snap("タイトル", runtime=120, release_physical="2010-05-01"),
        "b": _snap("タイトル", runtime=121, release_physical="2010-05-03"),
        "c": _snap("タイトル", runtime=120, release_physical="2014-01-01"),
        "d": _snap("タイトル", runtime=180, release_physical="2010-05-01"),
    }
    kinds = snapshot_kinds(snaps)
    assert kinds["c"] is K.REISSUE and kinds["d"] is K.SPECIAL and kinds["a"] is K.STANDARD


def test_deluxe_word_counts_only_when_sites_disagree() -> None:
    same = {"a": _snap("タイトル 豪華版"), "b": _snap("タイトル 豪華版")}
    assert set(snapshot_kinds(same).values()) == {K.STANDARD}
    mixed = {"a": _snap("タイトル 豪華版"), "b": _snap("タイトル")}
    assert snapshot_kinds(mixed)["a"] is K.SPECIAL


def test_single_edition_demotes_nothing() -> None:
    snaps = {"a": _snap("タイトル"), "b": _snap("タイトル")}
    assert decide(snaps, EditionFacts(seconds=7200, height=480)).demoted == set()


def test_dmm_selection_prefers_exact_plain_over_category() -> None:
    exact = frozenset({"gvg268", "7gvg268"})
    plain = "https://www.dmm.co.jp/digital/videoa/-/detail/=/cid=gvg268/"
    reissue_mono = "https://www.dmm.co.jp/mono/dvd/-/detail/=/cid=7gvg268so/"
    mono_plain = "https://www.dmm.co.jp/mono/dvd/-/detail/=/cid=7gvg268/"
    key = lambda u: DmmCrawler._selection_key(u, exact)  # noqa: E731
    assert key(plain) > key(reissue_mono)
    assert key(mono_plain) > key(reissue_mono)


def test_is_remaster_series() -> None:
    from amane.crawlers.editions import is_remaster_series

    assert is_remaster_series("AIリマスター（エスワン）") and is_remaster_series("Re-Master")
    assert not is_remaster_series("人妻シリーズ") and not is_remaster_series(None)


@pytest.mark.asyncio
async def test_remaster_series_is_not_used_and_the_original_series_wins() -> None:
    """(fork) 重制版归入原系列: DMM 的「AIリマスター（片商）」不当系列, 取链上别的来源给的原系列; 只有它时留空."""
    from tests.aggregate.test_engine import MockCrawler
    from tests.aggregate.test_rescue import BUS, DB, DMM, _film, _run

    crawlers = {
        DMM: MockCrawler(_film(series="AIリマスター（エスワン）")),
        DB: MockCrawler(_film(series="原系列")),
        BUS: MockCrawler(_film()),
    }
    result = await _run(crawlers, route=[DMM, DB, BUS])
    assert result.metadata.series == "原系列"
    only = await _run(
        {
            DMM: MockCrawler(_film(series="AIリマスター（エスワン）")),
            DB: MockCrawler(_film()),
            BUS: MockCrawler(_film()),
        },
        route=[DMM, DB, BUS],
    )
    assert not only.metadata.series


def test_special_edition_tag_follows_the_decided_kind_whatever_the_site() -> None:
    """(fork) 取值来源的快照被判为特典版 (标题 / 商品编号 / 片长) 就加「特典版」标签, 不论哪个站给出."""
    from amane.aggregate.models import AggregatedMetadata
    from amane.aggregate.special_edition import SPECIAL_EDITION_TAG, apply_special_edition_tag
    from amane.crawlers.editions import EditionKind as K
    from amane.crawlers.models import MediaMetadata

    result = AggregatedMetadata(number="ABC-123")
    result.field_sources = {"title": "mgs:ja"}
    fetched = {"mgs:ja": MediaMetadata(number="ABC-123", title="タイトル【特典映像付き】")}
    assert not apply_special_edition_tag(result, fetched)
    assert apply_special_edition_tag(result, fetched, kinds={"mgs:ja": K.SPECIAL})
    assert result.tags == [SPECIAL_EDITION_TAG]


def test_old_title_with_late_digital_date_is_not_a_reissue() -> None:
    """老片: DMM 配信日比 DVD 实体日晚几年是常态. 实体比实体, 配信日与没声明种类的 release 不参与, 不能整批降级."""
    from amane.aggregate.release_dates import pick_dates, source_of

    def snap(**kw: object) -> MediaMetadata:
        return MediaMetadata(number="X-1", title="タイトル", runtime=120, **kw)  # type: ignore[arg-type]

    snaps = {
        "dmm": snap(release_physical="2008-03-01", release_digital="2012-05-01"),
        "r18dev:ja": snap(release_physical="2008-03-01", release_digital="2012-05-01"),
        "javbus": snap(release="2012-05-01"),
        "javdb": snap(release="2008-03-01"),
    }
    out = decide(snaps, EditionFacts(seconds=7200, height=480))
    assert set(out.kinds.values()) == {K.STANDARD} and out.demoted == set()
    sources = [s for key, data in snaps.items() if (s := source_of(key, data)) is not None]
    picked = pick_dates(sources)
    assert picked.physical is not None and picked.physical[0] == "2008-03-01"
    assert picked.reissue is None


def test_real_reissue_by_physical_date_is_still_recognised() -> None:
    snaps = {
        "a": _snap("タイトル", release_physical="2008-03-01"),
        "b": _snap("タイトル", release_physical="2008-03-05"),
        "c": _snap("タイトル", release_physical="2015-06-01"),
    }
    assert snapshot_kinds(snaps)["c"] is K.REISSUE
    poster = ["https://pics.dmm.co.jp/mono/movie/adult/7gvg268so/7gvg268sops.jpg"]
    # so 后缀 + 比别的站晚两年: 再版 (GVG-268); 只有后缀、没有日期可比: 普通版
    late = _snap("タイトル", poster_urls=poster, release_physical="2018-10-18")
    assert (
        snapshot_kinds({"dmm": late, "r18dev:ja": _snap("タイトル", release_physical="2016-02-18")})["dmm"] is K.REISSUE
    )
    assert (
        snapshot_kinds({"dmm": _snap("タイトル", poster_urls=poster), "javdb": _snap("タイトル")})["dmm"] is K.STANDARD
    )


def test_so_suffix_with_the_same_date_is_a_normal_edition() -> None:
    """NSPS-675: DMM 商品号带 so, 各站日期都是 2018-02-25, 不是再版."""
    poster = ["https://pics.dmm.co.jp/mono/movie/adult/1nsps675so/1nsps675sops.jpg"]
    snaps = {
        "dmm": _snap("タイトル", release="2018-02-25", poster_urls=poster, release_physical="2018-02-25"),
        "javbus": _snap("タイトル", release="2018-02-25"),
        "r18dev:ja": _snap("タイトル", release="2018-02-25", release_physical="2018-02-25"),
    }
    assert snapshot_kinds(snaps)["dmm"] is K.STANDARD


def test_engine_inferred_edition_in_old_raw_is_not_a_source_fact() -> None:
    """旧版本把推断的版次写进了 raw (basis=mirror_sibling 且没有商品编号): 读取时忽略; 来源自己标的 (带商品编号) 照认."""
    from amane.aggregate.release_dates import is_reissue_snapshot
    from amane.crawlers.editions import EditionBasis, EditionRef

    inferred = EditionRef(kind=K.REISSUE, product_id="", basis=EditionBasis.MIRROR_SIBLING)
    own = EditionRef(kind=K.REISSUE, product_id="7gvg268so", basis=EditionBasis.MIRROR_SIBLING)
    assert not is_reissue_snapshot("dmm", _snap("タイトル", edition=inferred, release_physical="2012-01-01"))
    assert is_reissue_snapshot("dmm", _snap("タイトル", edition=own, release_physical="2012-01-01"))
    assert snapshot_kinds({"a": _snap("タイトル", edition=inferred)})["a"] is K.STANDARD
    assert snapshot_kinds({"a": _snap("タイトル", edition=own)})["a"] is K.REISSUE


def test_sdde733_special_file_matches_the_special_snapshots_when_only_one_standard_snapshot_is_left() -> None:
    """SDDE-733: 文件 164 分, 特典版快照 (r18dev / javdb) 都写 164, 普通版只剩 javbus 149 (javlibrary 这次没取到). 与普通版只差 10%
    以内, 光比普通版判不出; 与特典版快照的片长吻合就是特典版."""
    snaps = {
        "r18dev:jp": _snap("【SP特典版】タイトル", runtime=164),
        "r18dev:zh_cn": _snap("【SP特典版】タイトル", runtime=164),
        "javdb": _snap("【SP特典版】タイトル", runtime=164),
        "javbus": _snap("タイトル", runtime=149),
    }
    out = decide(snaps, EditionFacts(seconds=9814.8, height=2160))
    assert out.target is K.SPECIAL and out.basis == "file_duration_kind"
    assert out.demoted == {"javbus"}
    # 文件与普通版吻合: 仍取普通版
    standard = decide(snaps, EditionFacts(seconds=149 * 60, height=1080))
    assert standard.target is K.STANDARD
    # 文件片长两边都不吻合: 不乱判
    neither = decide(snaps, EditionFacts(seconds=156 * 60, height=1080))
    assert neither.target is K.STANDARD and neither.basis == ""


def test_clipped_file_near_a_split_snapshot_is_not_judged_split_when_only_one_standard_source_is_left() -> None:
    """普通版只剩一个来源时, 文件与分段版 / 特典版快照的片长要贴到 2 分钟内才判; 被剪短的文件恰好落在分段版片长附近 (差 3 分钟) 不判."""
    from amane.aggregate.edition_decision import _kind_by_runtime

    kinds = {"a": K.STANDARD, "b": K.SPLIT, "c": K.SPLIT}
    snaps = {"a": _snap("T", runtime=120), "b": _snap("T", runtime=100), "c": _snap("T", runtime=100)}
    assert _kind_by_runtime(103.0, kinds, snaps) is None  # 差 3 分钟 (在 10% 容差内, 但普通版只有一个来源): 不判
    assert _kind_by_runtime(101.5, kinds, snaps) is K.SPLIT  # 贴到 2 分钟内才判
    # 普通版有两个以上来源时仍按原容差
    kinds2 = {**kinds, "d": K.STANDARD}
    snaps2 = {**snaps, "d": _snap("T", runtime=120)}
    assert _kind_by_runtime(103.0, kinds2, snaps2) is K.SPLIT


def test_sole_standard_source_counts_independent_site_groups_and_ignores_the_old_nfo() -> None:
    """「普通版只有一个来源」按独立站点组算: r18dev 的两个语言节点只算一组; 旧 NFO (local_nfo) 不算来源."""
    from amane.aggregate.edition_decision import _kind_by_runtime

    snaps = {
        "r18dev:jp": _snap("T", runtime=120),
        "r18dev:zh_cn": _snap("T", runtime=120),
        "local_nfo": _snap("T", runtime=120),
        "x": _snap("T", runtime=100),
        "y": _snap("T", runtime=100),
    }
    kinds = {"r18dev:jp": K.STANDARD, "r18dev:zh_cn": K.STANDARD, "local_nfo": K.STANDARD, "x": K.SPLIT, "y": K.SPLIT}
    assert _kind_by_runtime(103.0, kinds, snaps) is None  # 三份普通版快照其实只有一个独立来源: 收紧
    snaps["javbus"] = _snap("T", runtime=120)
    kinds["javbus"] = K.STANDARD
    assert _kind_by_runtime(103.0, kinds, snaps) is K.SPLIT  # 两个独立站点组: 按原容差


def test_dvd_released_years_after_the_digital_original_is_not_a_reissue() -> None:
    """DMM 的 DVD 页同时给配信日与实体日: 配信 2022、DVD 2025, 实体日比别站 (r18dev 把配信日当实体日填) 晚三年, 但同一商品, 不是再版.
    (离线重算 5c81d31618c3: GAJK-001 / MDBK-222 / PKPD-035 / NSFS-015 被降级后片长改成别站的值)"""
    snaps = {
        "dmm": _snap("タイトル", runtime=135, release_physical="2025-01-20", release_digital="2022-07-09"),
        "r18dev:jp": _snap("タイトル", runtime=136, release_physical="2022-07-12", release_digital="2022-07-09"),
        "r18dev:zh_cn": _snap("タイトル", runtime=136, release_physical="2022-07-12", release_digital="2022-07-09"),
        "javbus": _snap("タイトル", runtime=135, release="2022-07-09"),
    }
    out = decide(snaps, EditionFacts(seconds=135.9 * 60, height=1080))
    assert set(out.kinds.values()) == {K.STANDARD} and out.demoted == set()
    # 没有早的配信日可证时, 实体日晚一年以上照旧判再版
    snaps["dmm"] = _snap("タイトル", runtime=135, release_physical="2025-01-20")
    assert snapshot_kinds(snaps)["dmm"] is K.REISSUE


def test_standard_product_picked_by_the_source_from_the_file_duration_is_not_compared_again() -> None:
    """两派片长各占一半 (93 对 75): 比中位数会把 dmm 判成特典版、r18dev 判成分割版, 整批没有普通版, 特典版站给的标题就加了「特典版」标签.
    r18dev 按文件片长选中了普通版商品, 来源自己的挑选作准, 不再参与比较 (NSPS-010)."""
    picked = EditionRef(kind=K.STANDARD, product_id="h_000x010", runtime=75, basis=EditionBasis.FILE_DURATION)
    snaps = {
        "dmm": _snap("タイトル", runtime=93),
        "nagae": _snap("タイトル", runtime=93),
        "r18dev:jp": _snap("タイトル", runtime=75, edition=picked),
        "r18dev:zh_cn": _snap("タイトル", runtime=75, edition=picked),
    }
    assert set(snapshot_kinds(snaps).values()) == {K.STANDARD}


@pytest.mark.parametrize(
    ("percent", "seconds", "gap"),
    [(5.0, 141 * 60, None), (3.0, 141 * 60, 6), (5.0, 150 * 60, 15)],
)
def test_edition_tolerance_percent_decides(percent: float, seconds: int, gap: int | None) -> None:
    """版次冲突与引擎共用设置里的容差: 135 分的片, 141 分的文件在 5% 内、超出 3%."""
    config = VideoInfoConfig(edition_tolerance_percent=percent)
    facts = EditionFacts(seconds=seconds, tolerance=EditionTolerance.from_settings(config))
    assert conflicting_minutes({"dmm": _snap("タイトル", 135)}, facts) == gap


@pytest.mark.parametrize(("minutes", "gap"), [(3.0, 5), (5.0, None)])
def test_edition_tolerance_minutes_decides(minutes: float, gap: int | None) -> None:
    config = VideoInfoConfig(edition_tolerance_minutes=minutes, edition_tolerance_percent=0)
    facts = EditionFacts(seconds=65 * 60, tolerance=EditionTolerance.from_settings(config))
    assert conflicting_minutes({"dmm": _snap("タイトル", 60)}, facts) == gap


def test_no_edition_conflict_when_the_engine_decided_from_the_file() -> None:
    """引擎已按文件名标记定了版次: 即使片长超出每个来源的容差也不算冲突."""
    snaps = {"dmm": _snap("タイトル", 100), "javbus": _snap("タイトル 特典版", 110)}
    named = EditionFacts(seconds=130 * 60, name="ABC-123-SP.mp4")
    assert decide(snaps, named).basis == "filename_marker"
    assert conflicting_minutes(snaps, named) is None
    assert conflicting_minutes(snaps, EditionFacts(seconds=130 * 60)) == 20


def test_deluxe_title_check_ignores_the_old_nfo() -> None:
    snaps = {
        "dmm": _snap("タイトル 豪華版", 200),
        "javbus": _snap("タイトル", 120),
        "local_nfo": _snap("タイトル", 120),
    }
    assert special_by_deluxe_title_only("dmm", snaps)


def test_one_abnormally_short_runtime_does_not_move_the_reference() -> None:
    """(fork, Q513) 不到别的来源一半的片长不进中位数: 否则贴合普通版的文件被判成特典版."""
    snapshots = {
        "dmm": _snap("タイトル", 240),
        "javbus": _snap("タイトル", 59),
        "javdb": _snap("タイトル【特典版】", 0),
    }
    assert decide(snapshots, EditionFacts(seconds=241 * 60)).target is EditionKind.STANDARD


@pytest.mark.parametrize(("minutes", "kind"), [(241, EditionKind.SPECIAL), (240, EditionKind.STANDARD)])
def test_closest_runtime_wins_when_two_editions_both_fit(minutes: int, kind: EditionKind) -> None:
    """(fork, Q513) 普通版与特典版都在容差内时取片长最接近文件的那个 (用户 12-21)."""
    snapshots = {"dmm": _snap("タイトル", 240), "avbase": _snap("タイトル【特典版】", 241)}
    assert decide(snapshots, EditionFacts(seconds=minutes * 60)).target is kind
