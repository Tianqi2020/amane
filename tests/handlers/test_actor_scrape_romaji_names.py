"""Q227: javdatabase 等要罗马字名的来源. r18dev 罗马字是「名 姓」, 与演员页地址同序, 原样用; 查找名里同词集的拉丁名换成罗马字写法."""

from amane.crawlers.actor.sites.javdatabase import slug_candidates
from amane.handlers.actor_scrape import _names_for


class _Romaji:
    needs_romaji_name = True


class _Plain:
    pass


def test_romaji_used_in_original_order_first_slug_matches() -> None:
    got = _names_for(_Romaji(), ["堀沢茉由"], ["Mayu Horisawa"])
    assert got == ["堀沢茉由", "Mayu Horisawa"]
    assert slug_candidates(got[1])[0] == "mayu-horisawa"


def test_family_given_latin_lookup_name_replaced_by_romaji_order() -> None:
    # 别的来源存了 Onodera Mayu (姓 名); r18dev 罗马字 Mayu Onodera; javdatabase 演员页 /idols/mayu-onodera/.
    got = _names_for(_Romaji(), ["小野寺真優", "Onodera Mayu"], ["Mayu Onodera"])
    assert got == ["小野寺真優", "Mayu Onodera"]
    assert slug_candidates(got[1])[0] == "mayu-onodera"


def test_unrelated_latin_name_kept_and_romaji_appended() -> None:
    assert _names_for(_Romaji(), ["Jane Doe"], ["Aoi Amano"]) == ["Jane Doe", "Aoi Amano"]


def test_other_sources_untouched_and_no_romaji_untouched() -> None:
    assert _names_for(_Plain(), ["Onodera Mayu"], ["Mayu Onodera"]) == ["Onodera Mayu"]
    assert _names_for(_Romaji(), ["Onodera Mayu"], []) == ["Onodera Mayu"]
