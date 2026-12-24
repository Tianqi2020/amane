"""minnano 演员名的拆分规则, 以及 サイズ 行在缺项时的取数.

真实页面在 ``cases/minnano`` (amane-testdata): 读音被填进站点名、带注记的别名与空读音各一例.
这里只覆盖无法用整页用例表达的边界, 以及没有名字时返回 ``None`` 的守卫.
"""

from __future__ import annotations

import html

import pytest

from amane.crawlers.actor.sites.minnano import (
    _parse_figure,
    _parse_name_line,
    minnano_work_title_aliases,
    parse_minnano_detail,
)
from amane.parsing.actor_name import normalize_actor_name
from amane.utils.text import normalize_long_text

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


def test_amateur_credits_and_phrases_in_alias_rows_are_not_aliases() -> None:
    """(fork) 空格分开的一段是普通词、整句称呼里夹着名字的不收; 库里清洗过的写法 (末尾的「-」已去掉) 也对得上."""
    rows = "".join(
        _alias_row(text)
        for text in (
            "かおり 素人 （ / ）",
            "かおりさん 試験の素人-Z- （ / ）",
            "試験酒場の看板娘かおりちゃん（FC2） （かおり / Kaori）",
            "試験川かおり （かおり / Kaori）",
        )
    )
    page = (
        '<div class="act-profile"><table><tr><td><h2>試験花子 （しけんはなこ / Shiken Hanako）</h2></td></tr>'
        f"{rows}</table></div>"
    )
    meta = parse_minnano_detail(page, page_url="u", base_url="https://www.minnano-av.com")
    assert meta is not None
    assert meta.aliases == ["しけんはなこ", "Shiken Hanako", "試験川かおり", "かおり", "Kaori"]
    titles = minnano_work_title_aliases(page)
    assert {"かおり素人", "かおりさん試験の素人-Z", "試験酒場の看板娘かおりちゃん"} <= titles
    assert not titles & set(meta.aliases)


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


def _wiki_page(**sections: str) -> str:
    """演员页的三个读者区块; 正文按站点的写法转义 (换行是 ``&lt;br /&gt;`` 加真换行)."""
    blocks = "".join(
        f'<h4>{title}\n<!-- Edit Area --><span class="tip"><span class="btnlnk">編集</span></span>\n</h4>\n'
        f'<p class="wiki">{html.escape(body)}</p>\n'
        for title, body in sections.items()
    )
    return (
        '<div class="act-profile"><table><tr><td><h2>山田花子</h2></td></tr></table></div>'
        f'<div id="profile-data"><h3>プロフィールデータ</h3>{blocks}</div>'
    )


_OLD_PROFILE = (
    "（１）生年月日：1990年1月2日<br />\n<br />\n"
    "（２）サイズ：Ｔ１６０ｃｍ・Ｂ８５ｃｍ(Ｅカップ)・Ｗ５８ｃｍ・Ｈ８６ｃｍ<br />\n"
)

# (id, 区块, 期望简介)
_OVERVIEW_CASES: list[tuple[str, dict[str, str], str | None]] = [
    ("都空着", {"人物": "", "来歴・略歴": "", "エピソード": ""}, None),
    (
        "成句的经历, 空行不留",
        {
            "来歴・略歴": "2015年3月1日、「山田花子」でＡＶデビュー。<br />\n<br />\n<br />\n所属事務所は「A社」。<br />\n"
        },
        "2015年3月1日、「山田花子」でＡＶデビュー。\n所属事務所は「A社」。",
    ),
    (
        "旧三围旧生日整段不要, 前后的正文照留",
        {
            "来歴・略歴": "2015年3月、「旧名」名義でＡＶデビュー。<br />\nプロフィールは所属事務所によれば<br />\n"
            f"{_OLD_PROFILE}としていた。<br />\n2017年5月、「山田花子」に改名。"
        },
        "2015年3月、「旧名」名義でＡＶデビュー。\n2017年5月、「山田花子」に改名。",
    ),
    (
        "引子接在句尾",
        {
            "来歴・略歴": f"2015年にデビュー。所属は不明。プロフィールは<br />\n{_OLD_PROFILE}となっている。<br />\n2016年に引退。"
        },
        "2015年にデビュー。\n2016年に引退。",
    ),
    (
        "没有收尾句",
        {"来歴・略歴": f"プロフィールは<br />\n{_OLD_PROFILE}2016年に引退。"},
        "2016年に引退。",
    ),
    (
        "半角括号、只写年龄、缺值",
        {
            "人物": "プロフィールは自身のブログによれば<br />\n(1)生年月日:20歳(1990年生まれ)<br />\n"
            "(2)サイズ:T**cm・B(カップ)・W・H<br />\nとする。<br />\n2016年に引退。"
        },
        "2016年に引退。",
    ),
    (
        "连写成一行",
        {
            "来歴・略歴": "2015年にデビュー。プロフィールは（１）生年月日：1990年1月2日（２）サイズ：Ｔ１６０としていた。2016年に引退。"
        },
        "2015年にデビュー。2016年に引退。",
    ),
    (
        "没有引子的条目",
        {"人物": "（１）生年月日：1990年1月2日<br />\n（２）サイズ：Ｔ１６０ｃｍ<br />\nとしていた。"},
        None,
    ),
    ("箭头链", {"来歴・略歴": "「旧名」[A社]→(2015年3月)→「山田花子」[B社]"}, None),
    ("罗列", {"来歴・略歴": "旧名 (20)：160 / B85(Eカップ) / W58 / H86<br />\n↓改名<br />\n山田花子 (21)：160"}, None),
    (
        "句子中途换行",
        {"来歴・略歴": "2017年5月、「山田花子」に改名し、<br />\n所属事務所も「B社」に移籍。"},
        "2017年5月、「山田花子」に改名し、所属事務所も「B社」に移籍。",
    ),
    ("本名与零碎备注不要", {"人物": "2015年にデビュー。本名は「田中」。趣味は料理。"}, "2015年にデビュー。"),
    ("只剩所属", {"来歴・略歴": "所属事務所は「A社」。<br />\nＡＶデビュー時芸名：旧名"}, None),
    (
        "句号后面的括号注记属于前一句",
        {
            "来歴・略歴": "「A社」より「B社」へ移籍。（2015年3月）<br />\n2016年に引退した。（A社公式、B社公式）本名は「田中」。（自称）"
        },
        "「A社」より「B社」へ移籍。（2015年3月）\n2016年に引退した。（A社公式、B社公式）",
    ),
    (
        "写着生日、三围数值的句子不要, 只提到的照留",
        {
            "人物": "生年月日は1990年1月2日。身長160cm、スリーサイズはB85・W58・H86。2015年の誕生日に写真集を発売。<br />\n"
            "Ｂ８５・Ｗ５８・Ｈ８６のスタイル。<br />\n2016年にスリーサイズの公表をやめた。"
        },
        "2015年の誕生日に写真集を発売。\n2016年にスリーサイズの公表をやめた。",
    ),
    (
        "条目编号去掉, 句子照留",
        {"来歴・略歴": "（１）2015年3月1日「A社」に移籍。<br />\n(2)2016年に「B社」へ。"},
        "2015年3月1日「A社」に移籍。\n2016年に「B社」へ。",
    ),
    (
        "没写句号、行尾带网址",
        {
            "エピソード": "2015年に写真集を発売した<br />\n現在は飲食店を経営している（2020年時点）<br />\n"
            "2016年に引退。https://example.com/news?id=1<br />\nhttps://example.com/<br />\n出演作一覧"
        },
        "2015年に写真集を発売した\n現在は飲食店を経営している（2020年時点）\n2016年に引退。",
    ),
    ("只有小标题", {"来歴・略歴": "所属事務所変遷。<br />\n改名と所属の変遷。<br />\n改名(所属事務所)履歴。"}, None),
    ("没有假名的经历", {"来歴・略歴": "2015年、所属事務所移籍。"}, "2015年、所属事務所移籍。"),
    (
        "几个区块之间空一行, 别的区块不取",
        {
            "人物": "2015年にデビュー。趣味は料理。",
            "エピソード": "引退後は大食いで知られる！",
            "AV以外への出演・掲載": "2016年、雑誌に掲載。",
        },
        "2015年にデビュー。\n\n引退後は大食いで知られる！",
    ),
    ("只有评论", {"人物": "とても綺麗です<br />\n笑顔が素敵！", "エピソード": "イベントにも参加していた"}, None),
    (
        "有经历的区块照取, 评论区块不取",
        {"来歴・略歴": "2016年に引退。", "エピソード": "とても綺麗です"},
        "2016年に引退。",
    ),
    (
        "没写年份的经历",
        {"来歴・略歴": "「旧名」でデビュー後、「山田花子」に改名。"},
        "「旧名」でデビュー後、「山田花子」に改名。",
    ),
    ("重复条目提示", {"人物": "①旧名（https://www.minnano-av.com/actress1.html）と重複しています。"}, None),
    (
        "重复条目提示之外的经历照取",
        {"人物": "旧名と重複しています。<br />\n2016年に引退。"},
        "2016年に引退。",
    ),
    (
        "同名提示之后写的是别人",
        {"人物": "2015年にデビュー。<br />\nモデルの「山田花子」は同姓同名の別人。<br />\n2010年に「A社」へ移籍。"},
        "2015年にデビュー。",
    ),
    ("在籍信息", {"来歴・略歴": "風俗：旧名（2020年1月現在在籍）<br />\n2016年に引退。"}, "2016年に引退。"),
    ("勤务信息", {"来歴・略歴": "2009年1月から3月までソープランドにて勤務。2016年に引退。"}, "2016年に引退。"),
    (
        "只写了年月的经历",
        {"来歴・略歴": "2024.10 所属事務所変更の旨、発表あり。"},
        "2024.10 所属事務所変更の旨、発表あり。",
    ),
    ("组合成员", {"人物": "アイドルユニット「B組」の元メンバー。"}, "アイドルユニット「B組」の元メンバー。"),
    (
        "对身体的评论不要, 作品名里的照留",
        {"来歴・略歴": "2015年、「豊胸の日」でデビュー。豊胸の疑惑あり。2016年に引退。"},
        "2015年、「豊胸の日」でデビュー。2016年に引退。",
    ),
    (
        "自报生日、年龄的变化不要",
        {
            "来歴・略歴": "2016年に改名。※改名前より年齢が2歳若くなっている。生年月日について記載変遷。<br />\n"
            "1990年1月2日生まれと明記されていた。"
        },
        "2016年に改名。",
    ),
    (
        "婚恋、涉案与工作地点不要",
        {
            "来歴・略歴": "2010年離婚した。2012年に逮捕。<br />\n2024年時点では飲食店で働いている。<br />\n2016年に引退。"
        },
        "2016年に引退。",
    ),
    (
        "括号与引号里的句号不断句",
        {"来歴・略歴": "2012年、B店（2013年1月閉店。）に勤務。「続・C。第2巻」の発売後に引退。趣味は料理。"},
        "2012年、B店（2013年1月閉店。）に勤務。「続・C。第2巻」の発売後に引退。",
    ),
    (
        "身高更正不要, 经历里提到的照留",
        {"来歴・略歴": "2015年に身長160cmとしてデビュー。デビュー時は150cmですが160cmが正しい身長です。"},
        "2015年に身長160cmとしてデビュー。",
    ),
    (
        "没有配对的引号照常断句",
        {"来歴・略歴": "「旧名でデビュー。趣味は料理。2016年に引退。"},
        "「旧名でデビュー。2016年に引退。",
    ),
    (
        "编辑留言不要",
        {"来歴・略歴": "2016年に改名。<br />\nといろいろ改名しているので確認お願いします"},
        "2016年に改名。",
    ),
    (
        "开头的介绍句, 生日括号去掉",
        {"人物": "山田花子 （Yamada Hanako:1990年1月2日生まれ）は、日本のAV女優。東京都出身。"},
        "山田花子は、日本のAV女優。東京都出身。",
    ),
    ("只有名义罗列", {"人物": "AV女優名：山田花子(やまだはなこ) / 別名：花子"}, None),
    ("只写了出身", {"人物": "東京都出身。"}, None),
    (
        "访客的猜测不要, 引号里的照留",
        {
            "来歴・略歴": "2015年3月、「旧名」でデビューと思われる。「これでいいの？」でデビュー。2016年に引退か？<br />\n"
            "2017年に復帰した可能性がある。2018年に引退（B社から？）"
        },
        "「これでいいの？」でデビュー。",
    ),
    (
        "纹身的评论不要",
        {"来歴・略歴": "「旧名」名義：タトゥー形跡あり。<br />\n2016年に引退。"},
        "2016年に引退。",
    ),
    ("只写了作品数的经历", {"人物": "その後、AV女優として７作品に出演。"}, "その後、AV女優として７作品に出演。"),
    ("残句不要", {"来歴・略歴": "本名は「田中」。とするものもある。2016年に引退。"}, "2016年に引退。"),
]


@pytest.mark.parametrize(
    ("sections", "expected"), [case[1:] for case in _OVERVIEW_CASES], ids=[case[0] for case in _OVERVIEW_CASES]
)
def test_overview(sections: dict[str, str], expected: str | None) -> None:
    meta = parse_minnano_detail(_wiki_page(**sections), page_url="u", base_url="https://www.minnano-av.com")
    assert meta is not None
    assert meta.overview == expected
    assert normalize_long_text(meta.overview) == expected  # 落库归一不再改一次
