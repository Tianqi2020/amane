"""minnano 演员名的拆分规则, 以及 サイズ 行在缺项时的取数.

真实页面在 ``cases/minnano`` (amane-testdata): 读音被填进站点名、带注记的别名与空读音各一例.
这里只覆盖无法用整页用例表达的边界, 以及没有名字时返回 ``None`` 的守卫.
"""

from __future__ import annotations

import pytest

from amane.crawlers.actor.sites.minnano import (
    _parse_figure,
    _parse_name_line,
    minnano_work_title_aliases,
    parse_minnano_detail,
)
from amane.parsing.actor_name import normalize_actor_name

# (id, 原始名字行, 同页标签, 期望展示名, 期望读音)
_NAME_CASES: list[tuple[str, str, frozenset[str], str, list[str]]] = [
    ("无括号", "三上悠亜", frozenset(), "三上悠亜", []),
    ("首尾空白", "  三上悠亜  ", frozenset(), "三上悠亜", []),
    ("空串", "", frozenset(), "", []),
    # 括号不在尾部时不拆分
    ("中段括号", "A (B) C", frozenset(), "A (B) C", []),
    # 整串只有括号组: 没有名字
    ("只有括号组", "（AV女優）", frozenset(), "", []),
    # 注记在前、读音在后: 只有最右边一组是读音
    (
        "注记加读音",
        "山岡志織(天然むすめ) （やまおかしおり / Yamaoka Shiori）",
        frozenset({"天然むすめ"}),
        "山岡志織",
        ["やまおかしおり", "Yamaoka Shiori"],
    ),
    # 括号里只有一个假名: 当读音收下
    ("括号内单段假名", "莉愛（りあ）", frozenset(), "莉愛", ["りあ"]),
    # 注记括号不并入读音
    ("注记括号", "莉愛（ガチん娘）", frozenset({"ガチん娘"}), "莉愛", []),
    # 角括号注记与名字后的年龄都不是名字的一部分
    ("角括号注记", "桜木美央【DTI系】", frozenset(), "桜木美央", []),
    (
        "角括号注记加读音",
        "桜木美央【DTI系】 （さくらぎみお / Sakuragi Mio）",
        frozenset(),
        "桜木美央",
        ["さくらぎみお", "Sakuragi Mio"],
    ),
    ("名字后年龄", "ななせ 23歳", frozenset(), "ななせ", []),
    (
        "名字后年龄与注记",
        "ななせ 23歳(ソープ嬢) （ななせ / Nanase）",
        frozenset(),
        "ななせ",
        ["ななせ", "Nanase"],
    ),
    # 读音的位置被填进站点名: 不像读音的按字形丢弃, 纯假名的只能靠同页标签判定
    ("读音位置汉字站点名", "わかな （天然むすめ / Wakana）", frozenset(), "わかな", ["Wakana"]),
    ("读音位置假名站点名", "わかな （しろハメ / Wakana）", frozenset({"しろハメ"}), "わかな", ["Wakana"]),
    ("读音位置无标签对照", "わかな （しろハメ / Wakana）", frozenset(), "わかな", ["しろハメ", "Wakana"]),
    # 读音的位置带斜杠的注记按段拆开
    ("读音位置多段", "きみか （きみか/ガチん娘 / Kimika）", frozenset({"ガチん娘"}), "きみか", ["きみか", "Kimika"]),
    # 读音缺失
    ("空读音", "久美(FC2) （ / ）", frozenset({"FC2"}), "久美", []),
]


@pytest.mark.parametrize(
    ("raw", "tags", "expected_name", "expected_readings"),
    [case[1:] for case in _NAME_CASES],
    ids=[case[0] for case in _NAME_CASES],
)
def test_parse_name_line(
    raw: str,
    tags: frozenset[str],
    expected_name: str,
    expected_readings: list[str],
) -> None:
    assert _parse_name_line(raw, tags) == (expected_name, expected_readings)


# (id, サイズ原文, 期望 (身高, 胸围, 腰围, 臀围, 罩杯)); 缺项的标号仍留在行内.
_FIGURE_CASES: list[tuple[str, str, tuple[int | None, int | None, int | None, int | None, str | None]]] = [
    ("完整", "T164 / B94(Fカップ) / W58 / H89 / S", (164, 94, 58, 89, "F")),
    ("鞋码尾段", "T149 / B79(Hカップ) / W52 / H78 / S21", (149, 79, 52, 78, "H")),
    ("身高空", "T / B83 / W61 / H89 / S", (None, 83, 61, 89, None)),
    ("三围空", "T150 / B(Dカップ) / W / H / S", (150, None, None, None, "D")),
    ("腰围空", "T160 / B86 / W / H88 / S", (160, 86, None, 88, None)),
    ("全空", "T / B / W / H / S", (None, None, None, None, None)),
    ("空串", "", (None, None, None, None, None)),
    ("全角", "Ｔ１６４ ／ Ｂ９４（Ｆカップ）／ Ｗ５８ ／ Ｈ８９", (164, 94, 58, 89, "F")),
    ("无标号", "164 / 94 / 58 / 89", (None, None, None, None, None)),
]


@pytest.mark.parametrize(
    ("raw", "expected"),
    [case[1:] for case in _FIGURE_CASES],
    ids=[case[0] for case in _FIGURE_CASES],
)
def test_parse_figure(
    raw: str,
    expected: tuple[int | None, int | None, int | None, int | None, str | None],
) -> None:
    assert _parse_figure(raw) == expected


def test_parse_detail_without_profile() -> None:
    assert (
        parse_minnano_detail("<html><body></body></html>", page_url="u", base_url="https://www.minnano-av.com") is None
    )


def test_parse_detail_without_name() -> None:
    page = '<div class="act-profile"><table><tr><td><h2>（AV女優）</h2></td></tr></table></div>'
    assert parse_minnano_detail(page, page_url="u", base_url="https://www.minnano-av.com") is None


def _alias_row(text: str) -> str:
    return f"<tr><td><span>別名</span><p>{text}</p></td></tr>"


def test_alias_rows_that_are_work_titles_are_not_aliases() -> None:
    """(fork) 2026-12 实例 (戸川なみ 的页面): 「別名」行里混着作品名、素人片的出演称呼; 连读音一起不要, 真的别名与「姓 名」写法照留."""
    rows = "".join(
        _alias_row(text)
        for text in (
            "中野まこ （なかのまこ / Nakano Mako）",
            "中原眞子 （ / ）",
            "山村 れい （ / ）",
            "Nanako Asahina（Japornxxx） （ななこあさひな / ）",
            "設楽りさ 東京恋人 （したらりさ / ）",
            "美人妻 昼下がりの変態黒パンスト倶楽部 なみさん （ / ）",
            "「おばさんレンタル」サービスリターンズ03 （ / ）",
            "外川さん（仮） OLちゃん。 （ / ）",
            "(注)女優名変更するな！！”宇野かな美”はあくまで別名！！ （かなやうの / ）",
        )
    )
    page = (
        '<div class="act-profile"><table><tr><td><h2>戸川なみ （とがわなみ / Togawa Nami）</h2></td></tr>'
        f"{rows}</table></div>"
    )
    meta = parse_minnano_detail(page, page_url="u", base_url="https://www.minnano-av.com")
    assert meta is not None
    assert "したらりさ" not in meta.aliases
    assert "かなやうの" not in meta.aliases
    assert meta.aliases == [
        "とがわなみ",
        "Togawa Nami",
        "中野まこ",
        "なかのまこ",
        "Nakano Mako",
        "中原眞子",
        "山村れい",
        "Nanako Asahina",
        "ななこあさひな",
    ]
    # 存量清理用 (入库时空格已收掉, 只能从原页认): 作品名行的写法连读音, 归一后给出; 收下的别名不在里面
    titles = minnano_work_title_aliases(page)
    assert {"設楽りさ東京恋人", "外川さん(仮)OLちゃん。"} <= titles
    assert "したらりさ" not in titles and "かなやうの" not in titles  # 读音不给: 删库里已有的行宁可少删
    assert not titles & {normalize_actor_name(a) for a in meta.aliases}
    assert minnano_work_title_aliases("<html></html>") == frozenset()


def test_slash_separated_written_forms_are_not_work_titles() -> None:
    """(fork) 「/」两边带空格的是同一个人的几种写法, 不当「中间有空格的作品名」(开发库实例)."""
    page = (
        '<div class="act-profile"><table><tr><td><h2>BJレナ （びーじぇいれな / BJ Lena）</h2></td></tr>'
        f"{_alias_row('BJ レナ / 일본인BJ레나 （びーじぇいれな / BJ Lena）')}</table></div>"
    )
    meta = parse_minnano_detail(page, page_url="u", base_url="https://www.minnano-av.com")
    assert meta is not None
    assert "BJ レナ/일본인BJ레나" in meta.aliases
    assert minnano_work_title_aliases(page) == frozenset()


def test_spaced_hiragana_reading_is_not_a_work_title() -> None:
    from amane.crawlers.actor.sites.minnano import _is_work_title

    assert not _is_work_title("あいかわ ゆら")
    assert not _is_work_title("アイカワ ユラ")
    assert _is_work_title("あいかわ ゆら と 夏休み")  # 三段以上仍是称呼 / 留言
