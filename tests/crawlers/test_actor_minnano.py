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
        f"{_alias_row('BJ レナ / 試験BJレナ （びーじぇいれな / BJ Lena）')}</table></div>"
    )
    meta = parse_minnano_detail(page, page_url="u", base_url="https://www.minnano-av.com")
    assert meta is not None
    assert "BJ レナ/試験BJレナ" in meta.aliases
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
    (
        "不讲经历的事实句照留",
        {"人物": "東京都出身。<br />\n趣味は料理。"},
        "東京都出身。\n趣味は料理。",
    ),
    (
        "私事照留",
        {"来歴・略歴": "本名は「田中」。2010年離婚した。2012年に逮捕。<br />\n2024年時点では飲食店で働いている。"},
        "本名は「田中」。2010年離婚した。2012年に逮捕。\n2024年時点では飲食店で働いている。",
    ),
    (
        "露骨描写照留",
        {"来歴・略歴": "2016年に無修正で中出し解禁。<br />\n「旧名」名義：タトゥー形跡あり。"},
        "2016年に無修正で中出し解禁。\n「旧名」名義：タトゥー形跡あり。",
    ),
    (
        "生日三围、旧资料、箭头链、编号、名词罗列照留",
        {
            "来歴・略歴": "プロフィールは<br />\n（１）生年月日：1996年3月3日生まれ<br />\n"
            "（２）サイズ：T150cm・B78cm<br />\n「A」[X]→「B」[Y]<br />\n所属事務所変遷。"
        },
        "プロフィールは\n（１）生年月日：1996年3月3日生まれ\n（２）サイズ：T150cm・B78cm\n「A」[X]→「B」[Y]\n所属事務所変遷。",
    ),
    (
        "猜测去掉, 引号里的照留",
        {
            "来歴・略歴": "2015年3月、「旧名」でデビューと思われる。「これでいいの？」でデビュー。2016年に引退か？<br />\n"
            "2017年に復帰した可能性がある。豊胸疑惑あり。<br />\n2018年ごろ引退の模様。離婚したと言われている。"
        },
        "「これでいいの？」でデビュー。",
    ),
    (
        "括号里的推定年龄只去掉括号, 「＝…か？」只去掉后半",
        {"来歴・略歴": "『作品』[2002-10-25]（公開時推定年齢：38歳）<br />\n2023年に事務所に所属＝AV女優復活か？"},
        "『作品』[2002-10-25]\n2023年に事務所に所属",
    ),
    (
        "事实里提到猜测但本人否定的照留",
        {"来歴・略歴": "姉妹ではないかとの憶測が飛び交ったが、西野翔が否定している。"},
        "姉妹ではないかとの憶測が飛び交ったが、西野翔が否定している。",
    ),
    (
        "评论去掉",
        {
            "人物": "とても綺麗です<br />\n笑顔が素敵！<br />\n中途半端な陰毛処理がそそる。<br />\n"
            "早期の無修正解禁が望まれる女優さん。<br />\nスレンダー長身美女<br />\n2016年に引退。"
        },
        "2016年に引退。",
    ),
    (
        "观后感与论坛帖从那一行起整段去掉, 别的区块照取",
        {
            "人物": "2015年にデビュー。<br />\nここで感想を書く。<br />\n脚がいい。",
            "エピソード": "引退した。<br />\n2ちゃんねる　から<br />\n921 ：名無しさん＠ピンキー<br />\n本当らしい",
        },
        "2015年にデビュー。\n\n引退した。",
    ),
    (
        "给编辑与管理员的话不要",
        {
            "来歴・略歴": "2016年に改名。<br />\nいろいろ改名しているので確認お願いします<br />\n"
            "管理人は削除しなさいよ。<br />\n旧名と重複しています。"
        },
        "2016年に改名。",
    ),
    (
        "网址、广告链接串、只剩符号的行不要",
        {
            "エピソード": "2016年に引退。https://example.com/news?id=1<br />\nhttps://example.com/<br />\n.<br />\n"
            'abc <a href="http://spam.invalid/">x</a>'
        },
        "2016年に引退。",
    ),
    (
        "行尾顿号接下一行",
        {"来歴・略歴": "2016年に引退し、<br />\n2017年に復帰。"},
        "2016年に引退し、2017年に復帰。",
    ),
    (
        "同名另一个人的内容不取",
        {"人物": "2015年にデビュー。<br />\n歌手の「山田花子」は同姓同名の別人。<br />\n身長167cm"},
        "2015年にデビュー。",
    ),
    (
        "编者取舍说明、传闻爆料、宣传夸赞、讽刺去掉; 本人公开说过的照留",
        {
            "人物": "従って、ここでは<br />\n（１）生年月日：1995年11月11日<br />\nとする。<br />\n"
            "ここでは所属事務所のものを採用する。<br />\n芸人と不倫。<br />\nファンの間で指摘された。<br />\n"
            "人々の心を掴んで離さない。<br />\n急に「巨乳化」している。<br />\nレズビアンを公言。"
        },
        "（１）生年月日：1995年11月11日\nレズビアンを公言。",
    ),
    (
        "带着事实的混合句照留",
        {
            "来歴・略歴": "2003年生まれとすれば有り得ない。<br />\nAV女優お決まりの年齢詐称。<br />\n"
            "2011年7月1日リリースの作品がデビュー作だと思われる。"
        },
        "2003年生まれとすれば有り得ない。\nAV女優お決まりの年齢詐称。\n2011年7月1日リリースの作品がデビュー作だと思われる。",
    ),
    (
        "整页是恶搞履历的整页不取",
        {"人物": "ラーメン店を開店。", "エピソード": "本堂を放火。現在は示談済み。"},
        None,
    ),
    (
        "只命中一类恶搞标志词的只去掉那一句",
        {"人物": "2015年にデビュー。<br />\n相手とは示談済み。<br />\n趣味は料理。"},
        "2015年にデビュー。\n趣味は料理。",
    ),
    (
        "只有旁证词的照留",
        {"人物": "放火事件の現場に居合わせた。"},
        "放火事件の現場に居合わせた。",
    ),
    (
        "句子里提到感想的不截断",
        {"人物": "ファンの感想をブログで募集した。<br />\n2016年に引退。"},
        "ファンの感想をブログで募集した。\n2016年に引退。",
    ),
    (
        "观后感小标题起整段不取",
        {"人物": "2015年にデビュー。<br />\n【感想】<br />\n脚がいい。", "エピソード": "引退した。<br />\n感想：最高"},
        "2015年にデビュー。\n\n引退した。",
    ),
    (
        "带可能性、疑惑、期待、愿望字样的事实句照留",
        {
            "人物": "将来を期待された。<br />\n活動の可能性を広げた。<br />\n不倫疑惑を否定した。<br />\n"
            "いつか海外でやってみたい。"
        },
        "将来を期待された。\n活動の可能性を広げた。\n不倫疑惑を否定した。\nいつか海外でやってみたい。",
    ),
    ("只有评论", {"人物": "とても綺麗です<br />\n笑顔が素敵！"}, None),
    (
        "网址后的出处注记一起去掉",
        {"人物": "２０１９年１月、移籍。<br />\n＊https://twitter.com/x/status/1(2019-1-29付けツイッター記事)"},
        "２０１９年１月、移籍。",
    ),
    ("网址后别的括号照留", {"人物": "引退した。https://example.com/x（事務所発表）"}, "引退した。（事務所発表）"),
    ("露骨评论", {"人物": "素人時にFC2ライブにチャット出演　もちろん修正なしのもろ見せ"}, None),
    (
        "别的区块不取",
        {"人物": "趣味は料理。", "AV以外への出演・掲載": "2016年、雑誌に掲載。"},
        "趣味は料理。",
    ),
]


@pytest.mark.parametrize(
    ("sections", "expected"), [case[1:] for case in _OVERVIEW_CASES], ids=[case[0] for case in _OVERVIEW_CASES]
)
def test_overview(sections: dict[str, str], expected: str | None) -> None:
    meta = parse_minnano_detail(_wiki_page(**sections), page_url="u", base_url="https://www.minnano-av.com")
    assert meta is not None
    assert meta.overview == expected
    assert normalize_long_text(meta.overview) == expected  # 落库归一不再改一次


def test_q529_alias_that_is_also_a_tag_keeps_its_name() -> None:
    """(fork, Q529) 別名行的名字同时出现在タグ里: 正文照收, 不能只留下读音."""
    html = (
        '<div class="act-profile"><h2>柚月あい （ゆづきあい / Yuzuki Ai）</h2><table>'
        f"{_alias_row('中山こころ （なかやまこころ / Nakayama Kokoro）')}</table></div>"
        "</div>"
    ).replace(
        "</table></div>",
        '<tr><td><span>タグ</span><div class="tagarea"><a>中山こころ</a></div></td></tr></table></div>',
    )
    meta = parse_minnano_detail(html, page_url="https://x.invalid/actress1.html", base_url="https://x.invalid")
    assert meta is not None and "中山こころ" in meta.aliases
