"""系列清单里其它发行形态 (蓝光 / DOD / 限定套装 / 赠品 / K9 与 TK / DK 前缀) 的归并: 有旁证才归并, 不误伤别的作品."""

import pytest

from amane.crawlers.work_editions import (
    FORM_BLURAY,
    FORM_BONUS,
    FORM_DOD,
    FORM_EC,
    FORM_LIMITED,
    FORM_OTHER,
    FORM_RENTAL,
    FORM_VERTICAL,
    CatalogEntry,
    classify_editions,
    editions_of,
    other_edition_numbers,
)


def _e(number: str, cid: str | None = None, title: str | None = None) -> CatalogEntry:
    return CatalogEntry(number, cid, title)


@pytest.mark.parametrize(
    ("variant", "base", "form"),
    [
        (_e("START-371-EC", "1start371ec", "【数量限定】x"), "START-371", FORM_EC),
        (_e("SONE-251BOD", "sone251bod", "x （BOD）"), "SONE-251", FORM_BLURAY),
        (_e("STARS-154BOD", "1stars00154bod", "x （ブルーレイディスク） （BOD）"), "STARS-154", FORM_BLURAY),
        (_e("STARS154BOD", "1stars00154bodr", "x （ブルーレイディスク）"), "STARS-154", FORM_BLURAY),
        (_e("RCT-203DOD", "1rct203redod", "x （DOD）"), "RCT-203", FORM_DOD),
        (_e("APNS-009DOD", "apns009dod", "x （DOD）"), "APNS-009", FORM_DOD),
        # 厂牌本身以 TK 开头 (TKI): 不能把 TK 当前缀吃掉, 否则基础番号成了 I-005.
        (_e("TKI-005DOD", "tki005dod", "x （DOD）"), "TKI-005", FORM_DOD),
        (_e("DOKS-630TA", "h_139doks630ta", "【数量限定】x"), "DOKS-630", FORM_BONUS),
        (_e("DORR-012TKA", "h_139dorr012tka", "【数量限定】x"), "DORR-012", FORM_BONUS),
        (_e("DORR-012TKB", "h_139dorr012tkb", "【数量限定】x"), "DORR-012", FORM_BONUS),
        (_e("K9PRED-796", "k9pred796", "【FANZA限定】x"), "PRED-796", FORM_LIMITED),
        (_e("K-009", "k9snos237", "【FANZA限定】x"), "SNOS-237", FORM_LIMITED),
        (_e("TKXVSR-886", "tkxvsr886"), "XVSR-886", FORM_LIMITED),
        (_e("DKXVSR-886", "dkxvsr886"), "XVSR-886", FORM_LIMITED),
        (_e("RSDMU-931", "1rsdmu931r", "x"), "SDMU-931", FORM_RENTAL),
        (_e("RSDMF-001", "1rsdmf001r", "x"), "SDMF-001", FORM_RENTAL),
        (_e("RRCT-138", "1rrct138r", "x"), "RCT-138", FORM_RENTAL),
        (_e("RSTARS-154", "1rstars154r", "x"), "STARS-154", FORM_RENTAL),
        # 没有 content_id 时按番号写法判
        (_e("ABC-123BOD", None, "x （BOD）"), "ABC-123", FORM_BLURAY),
        (_e("ABC-123-EC", None), "ABC-123", FORM_EC),
    ],
)
def test_variant_is_folded_under_its_base(variant: CatalogEntry, base: str, form: str) -> None:
    base_number = base
    found = classify_editions([_e(base_number), variant])
    assert len(found) == 1
    (edition,) = found.values()
    assert (edition.base, edition.form) == (base, form)


def test_no_base_and_no_title_marker_keeps_the_work_independent() -> None:
    """基础番号不在清单里、标题也没有形态标记: 保留为独立作品."""
    assert classify_editions([_e("TKAAA-001", "tkaaa001"), _e("ABC-123BOD", "abc123bod", "普通标题")]) == {}


def test_title_marker_folds_even_when_base_is_missing() -> None:
    found = classify_editions([_e("ABC-123BOD", "abc123bod", "标题 （BOD）")])
    assert [e.base for e in found.values()] == ["ABC-123"]


@pytest.mark.parametrize(
    "entry",
    [
        _e("SDDE-733-V", "1sdde00733v"),  # 特典版: 内容不同, 归特典版规则
        _e("ABW-100EX", "1abw00100ex"),
        _e("FLN-001SP", "flnsp001"),
        _e("SSIS-497", "ssis00497"),
        _e("SGKI-110", "1sgki00110b"),  # 配信分割 a / b / c
        _e("TKO-123", "tko00123"),  # 真实厂牌前缀 TKO: 去掉 TK 后的 O-123 不在清单里
        _e("DOD-001", "dod00001"),
        _e("BOD-123", "bod00123"),
        _e("T28-595", "t2800595"),
        _e("MIDE-824", "mide00824"),
    ],
)
def test_ordinary_and_special_edition_numbers_are_not_folded(entry: CatalogEntry) -> None:
    other = [_e("RCT-138"), _e("SDDE-733"), _e("ABW-100"), _e("FLN-001"), _e("SGKI-110")]
    assert entry.number not in {*classify_editions([entry, *other])}


def test_editions_of_groups_by_base_and_other_edition_numbers_includes_dk_tk() -> None:
    entries = [_e("XVSR-886"), _e("TKXVSR-886", "tkxvsr886"), _e("XVSR-886BOD", "xvsr886bod", "（BOD）"), _e("A-001")]
    grouped = editions_of(classify_editions(entries))
    assert [n for n, _ in grouped["XVSR-886"]] == ["TKXVSR-886", "XVSR-886BOD"]
    assert other_edition_numbers(entries) == {"TKXVSR-886", "XVSR-886BOD"}


def test_rental_needs_corroboration_and_does_not_hit_r_labels() -> None:
    """レンタル版: 基础不在清单且标题也对不上时保留独立; 以 R 开头的正常番号 (没有 r 后缀) 不受影响."""
    assert classify_editions([_e("RSDMU-931", "1rsdmu931r", "x")]) == {}
    # 只凭同标题不够: 别的番号 (SDMU-999) 共用标题不是旁证
    assert classify_editions([_e("RSDMU-931", "1rsdmu931r", "同标题"), _e("SDMU-999", "1sdmu999", "同标题")]) == {}
    # 同标题的作品就是基础番号本身 (基础在清单里) 或同基础的另一租赁版: 是旁证
    found = classify_editions([_e("RSDMU-931", "1rsdmu931r", "同标题"), _e("RSDMU-931B", "2rsdmu931r", "同标题")])
    assert sorted(e.base or "" for e in found.values()) == ["SDMU-931", "SDMU-931"]
    normal = [_e("ROYD-353", "royd00353", "t"), _e("OYD-353", "oyd00353", "t"), _e("RKI-726", "rki00726", "u")]
    assert classify_editions(normal) == {}


BASE_TITLE = "人妻の秘密の午後を描いた長めの作品名"


@pytest.mark.parametrize(
    ("variant", "base", "form"),
    [
        # 前缀多出的限定商品: 标题与基础作品同名或接着赠品说明
        (_e("FTKTABW-294", "ftktabw294", f"【FANZA限定】{BASE_TITLE} 特典DVD付き"), "ABW-294", FORM_LIMITED),
        (_e("ZTKTABW-294", "ztktabw294", f"【数量限定】{BASE_TITLE}"), "ABW-294", FORM_LIMITED),
        # tk 拆法会得到 TABW: 清单里有更短的已知字母段时以它为准
        (_e("TKTABW-294", "tktabw294", f"【FANZA限定】{BASE_TITLE}"), "ABW-294", FORM_LIMITED),
        (_e("D1ABW-294", "d1abw294", BASE_TITLE), "ABW-294", FORM_OTHER),
        (_e("ABW-294TK1", "abw294tk1", f"【数量限定】{BASE_TITLE}"), "ABW-294", FORM_LIMITED),
        (_e("ABW-294B", "abw294b", f"{BASE_TITLE}（Ultra HD Blu-ray）"), "ABW-294", FORM_BLURAY),
        (_e("TABW-294", "tabw294", f"【スマホ推奨】{BASE_TITLE}"), "ABW-294", FORM_VERTICAL),
        (_e("GTKTABW-294", "gtktabw294", f"{BASE_TITLE}（DOD）"), "ABW-294", FORM_DOD),
    ],
)
def test_prefix_and_suffix_variants_with_matching_title(variant: CatalogEntry, base: str, form: str) -> None:
    found = classify_editions([_e("ABW-294", "118abw294", BASE_TITLE), variant])
    assert {number: (e.base, e.form) for number, e in found.items()} == {variant.number: (base, form)}


SERIES_TITLE = "シリーズ名サンプル 記念特別盤 全4時間"


@pytest.mark.parametrize(
    ("variant", "folded"),
    [
        # 基础作品标题末尾多演员名、实体版不带: 带形态标记时按「基础作品标题以它开头」归并
        (_e("BDXYZ-050", "24bdxyz050", f"{SERIES_TITLE} （ブルーレイディスク）"), True),
        (_e("XYZ-050BOD", "24xyz050bod", f"{SERIES_TITLE} （BOD）"), True),
        # 没有形态标记: 只差演员名不够, 保留独立
        (_e("BDXYZ-050", "24bdxyz050", SERIES_TITLE), False),
        # 带标记但实体版的标题太短 (只剩一个词), 不拿来比
        (_e("BDXYZ-050", "24bdxyz050", "シリーズ （ブルーレイディスク）"), False),
        # 数字对不上: 标题再像也不归并
        (_e("BDXYZ-051", "24bdxyz051", f"{SERIES_TITLE} （ブルーレイディスク）"), False),
    ],
)
def test_marked_variant_folds_when_base_title_adds_performer(variant: CatalogEntry, folded: bool) -> None:
    found = classify_editions([_e("XYZ-050", "24xyz00050", f"{SERIES_TITLE} 演員名"), variant])
    expected = {variant.number: ("XYZ-050", FORM_BLURAY)} if folded else {}
    assert {number: (e.base, e.form) for number, e in found.items()} == expected


@pytest.mark.parametrize(
    "variant",
    [
        # 只多一个不认识的后缀、标题也没有形态标记: 可能是分割的一部
        _e("ABW-294A", "abw294a", BASE_TITLE),
        # 特典版后缀 / 标题: 内容不同的另一个商品
        _e("ABW-294SP", "abw294sp", BASE_TITLE),
        _e("XABW-294", "xabw294", f"{BASE_TITLE}【MGSだけのおまけ映像付き+15分】"),
        # 标题不同: 同号不同片
        _e("XABW-294", "xabw294", "まったく別の題名をつけた作品です"),
        # 重制 / 再版交给种类判定
        _e("KABW-294", "kabw294", f"{BASE_TITLE}【4Kリマスター】"),
        _e("PBABW-294", "pbabw294", f"【プレイバック】{BASE_TITLE}"),
    ],
)
def test_affixed_numbers_that_are_not_other_editions(variant: CatalogEntry) -> None:
    assert classify_editions([_e("ABW-294", "118abw294", BASE_TITLE), variant]) == {}


def test_short_base_title_is_not_compared() -> None:
    """基础作品标题比对键太短: 系列里常见同名, 不凭标题归并."""
    assert classify_editions([_e("ABW-294", None, "人妻"), _e("D1ABW-294", "d1abw294", "人妻")]) == {}


@pytest.mark.parametrize(
    ("entry", "base"),
    [
        # 基础作品不在清单里, 照样是限定版: 有后缀时去掉后缀, 只有前缀时用清单里出现过的字母段
        (_e("NHDTB-736TK1", None, "【数量限定】作品名"), "NHDTB-736"),
        (_e("ZTKTABW-313", "ztktabw313", "【FANZA限定】作品名"), "ABW-313"),
        (_e("QQQ-001", None, "【DMM限定】作品名"), None),
    ],
)
def test_limited_marker_without_base(entry: CatalogEntry, base: str | None) -> None:
    found = classify_editions([_e("ABW-294", "118abw294", BASE_TITLE), entry])
    assert {number: (e.base, e.form) for number, e in found.items()} == {entry.number: (base, FORM_LIMITED)}
    groups = editions_of(found)
    assert all(base_number is not None for base_number in groups)


@pytest.mark.parametrize(
    ("other", "folded"),
    [
        pytest.param(_e("T-28523", "55t28523r", BASE_TITLE), True, id="rental"),
        pytest.param(_e("T-28523", "55t28523", BASE_TITLE), False, id="not-rental"),
        pytest.param(_e("T-28523", "55t28523r", "まったく別の内容を持つ作品の名前"), False, id="other-title"),
        pytest.param(_e("T-28524", "55t28524r", BASE_TITLE), False, id="other-digits"),
    ],
)
def test_rental_whose_number_differs_only_by_hyphen_position(other: CatalogEntry, folded: bool) -> None:
    """(fork) Q476: ``T-28523`` (租赁 cid) 与普通版 ``T28-523`` 是同一部."""
    found = classify_editions([_e("T28-523", "55t2800523", BASE_TITLE), other])
    expected = {"T-28523": ("T28-523", FORM_RENTAL)} if folded else {}
    assert {number: (e.base, e.form) for number, e in found.items()} == expected
