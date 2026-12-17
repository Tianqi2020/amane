"""系列清单里其它发行形态 (蓝光 / DOD / 限定套装 / 赠品 / K9 与 TK / DK 前缀) 的归并: 有旁证才归并, 不误伤别的作品."""

import pytest

from amane.crawlers.work_editions import (
    FORM_BLURAY,
    FORM_BONUS,
    FORM_DOD,
    FORM_EC,
    FORM_LIMITED,
    FORM_RENTAL,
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
    assert sorted(e.base for e in found.values()) == ["SDMU-931", "SDMU-931"]
    normal = [_e("ROYD-353", "royd00353", "t"), _e("OYD-353", "oyd00353", "t"), _e("RKI-726", "rki00726", "u")]
    assert classify_editions(normal) == {}
