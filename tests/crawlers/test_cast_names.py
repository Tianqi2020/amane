"""(fork) wiki 出演者栏的名字清洗 (台账 Q213)."""

from __future__ import annotations

import pytest

from amane.crawlers.actor.sites.sougouwiki import parse_page
from amane.crawlers.cast_names import clean_cast_names, has_cast_note
from amane.crawlers.sites.sougouwiki_film import parse_table_page


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("波多野結衣", ["波多野結衣"]),
        ("(3人目)", []),
        ("(6人目茶髪)", []),
        ("2人目", []),
        ("([[]])", []),
        ("(同僚)", []),
        ("宮野ゆかなほか計9名", ["宮野ゆかな"]),
        ("平清香(黄9番)ほか", ["平清香"]),
        ("はるのるみ(青8番)", ["はるのるみ"]),
        ("日高結愛・西尾れむ", ["日高結愛", "西尾れむ"]),
        ("あん・みお", ["あん", "みお"]),
        ("ミア・カリファ", ["ミア・カリファ"]),
        ("葵つかさ（葵司）", ["葵つかさ（葵司）"]),
        ("ほか", []),
        ("12", []),
        ("", []),
        ("日高結愛・", ["日高結愛"]),
        ("田中他", ["田中他"]),  # 结尾单独一个「他」不删
        ("田中他3名", ["田中"]),
        ("田中他多数", ["田中"]),
    ],
)
def test_clean_cast_names(raw: str, expected: list[str]) -> None:
    assert clean_cast_names(raw) == expected
    assert has_cast_note(raw) == (expected != [raw.strip()])


def test_actor_page_cast_line_is_cleaned() -> None:
    page = (
        '<div class="user-area"><h3>試験花子</h3><div class="wiki-section-body">'
        "2024/05/01 TST-001<br>タイトル<br>出演者：試験花子／日高結愛・西尾れむ／(3人目)／宮野ゆかなほか計9名<br></div></div>"
    )
    (work,) = parse_page(page).works
    assert work.cast == ["試験花子", "日高結愛", "西尾れむ", "宮野ゆかな"]


def test_film_table_cast_cell_is_cleaned() -> None:
    page = (
        "<table><tr><th>NO</th><th>TITLE</th><th>ACTRESS</th></tr>"
        "<tr><td>TST-001</td><td>題</td><td><a>試験花子</a> <a>2人目</a> <a>はるのるみ(青8番)</a> <a>日高結愛・西尾れむ</a></td></tr></table>"
    )
    assert parse_table_page(page).rows[0].cast == ("試験花子", "はるのるみ", "日高結愛", "西尾れむ")
