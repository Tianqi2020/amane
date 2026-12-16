"""(fork) 版次: 快照定版次、文件定版次、商品级字段只取同版次快照 (SDMS-491 / KDFE-054 / ABF-164 / SVVRT-052)."""

import pytest

from amane.aggregate.edition_decision import EditionFacts, decide, snapshot_kinds
from amane.crawlers.editions import (
    EditionKind,
    cid_edition_kind,
    marker_kind,
    strip_edition_markers,
)
from amane.crawlers.models import MediaMetadata
from amane.crawlers.sites.dmm import DmmCrawler

K = EditionKind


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
        ("普通のタイトル", None),
    ],
)
def test_title_markers(title: str, kind: EditionKind | None) -> None:
    assert marker_kind(title) is kind


def test_cid_suffix_kinds_and_marker_stripping() -> None:
    assert cid_edition_kind("1sdms00491ai") is K.REMASTER
    assert cid_edition_kind("7gvg268so") is K.REISSUE and cid_edition_kind("h_1234abc00123rejo") is K.REISSUE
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
        "a": _snap("タイトル", runtime=120, release="2010-05-01"),
        "b": _snap("タイトル", runtime=121, release="2010-05-03"),
        "c": _snap("タイトル", runtime=120, release="2014-01-01"),
        "d": _snap("タイトル", runtime=180, release="2010-05-01"),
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
