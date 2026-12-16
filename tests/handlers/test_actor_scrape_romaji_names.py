"""Q227: javdatabase 等要罗马字名的来源, 查找名里已有的拉丁「姓 名」要换成「名 姓」先试."""

from amane.handlers.actor_scrape import _names_for


class _Romaji:
    needs_romaji_name = True


class _Plain:
    pass


def test_latin_lookup_name_in_family_given_order_is_flipped_first() -> None:
    # 真实数据: 别的来源存了 Onodera Mayu, r18dev 罗马字也是 Onodera Mayu; javdatabase 演员页是 /idols/mayu-onodera/.
    got = _names_for(_Romaji(), ["小野寺真優", "Onodera Mayu"], ["Onodera Mayu"])
    assert got == ["小野寺真優", "Mayu Onodera"]


def test_romaji_only_is_appended_flipped() -> None:
    assert _names_for(_Romaji(), ["ジューン・ラブジョイ"], ["Lovejoy June"]) == ["ジューン・ラブジョイ", "June Lovejoy"]


def test_latin_name_not_matching_romaji_kept() -> None:
    got = _names_for(_Romaji(), ["Aoi Amano", "天野碧"], ["Amano Aoi"])
    # 已是「名 姓」的同词集名也统一成罗马字反序 (同一个人, 爬虫按词集去重), 不重复追加
    assert got == ["Aoi Amano", "天野碧"]
    assert _names_for(_Romaji(), ["Jane Doe"], ["Amano Aoi"]) == ["Jane Doe", "Aoi Amano"]


def test_other_sources_untouched_and_no_romaji_untouched() -> None:
    assert _names_for(_Plain(), ["Onodera Mayu"], ["Onodera Mayu"]) == ["Onodera Mayu"]
    assert _names_for(_Romaji(), ["Onodera Mayu"], []) == ["Onodera Mayu"]
