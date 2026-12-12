"""normalize_long_text 表测试."""

from __future__ import annotations

import pytest

from amane.config import DEFAULT_TITLE_NOISE_PATTERNS
from amane.utils.text import (
    normalize_long_text,
    strip_number_prefix,
    strip_promo_boilerplate,
    strip_title_noise,
)

CASES: list[tuple[str | None, str | None]] = [
    (None, None),
    ("", None),
    ("   ", None),
    ("\xa0", None),
    ("<br>", None),
    ("<p></p>", None),
    # 换行: 标签与空行
    ("前戏<br>高潮", "前戏\n高潮"),
    ("前戏<br/>高潮", "前戏\n高潮"),
    ("前戏<br />高潮", "前戏\n高潮"),
    ("前戏<BR>高潮", "前戏\n高潮"),
    ("一<br><br>二", "一\n\n二"),
    ("第一行\r\n第二行", "第一行\n第二行"),
    ("第一行\r第二行", "第一行\n第二行"),
    ("<div><p>甲<br />乙</p></div>", "甲\n乙"),
    ("a\n\n\n\nb", "a\n\nb"),
    ("  首  \n  尾  ", "首\n尾"),
    # 实体: 解码一次, 不产生二次转义
    ("S&amp;M プレイ", "S&M プレイ"),
    ("&#038;演出", "&演出"),
    ("AT&amp;amp;T", "AT&amp;T"),
    # 异体空白收成普通空格
    ("a&nbsp;b", "a b"),
    ("a\u2003b", "a b"),
    ("a\u3000b", "a b"),
    # 非法 XML 字符剥离
    ("a\x0bb\x0cc", "abc"),
    ("a\x00b", "ab"),
    # 不是标签的尖括号保持原样
    ("5 < 6 > 4", "5 < 6 > 4"),
    ("A &lt; B", "A < B"),
    # 实体编码的标签按标签处理 (幂等优先)
    ("x &lt;br&gt; y", "x\ny"),
]


@pytest.mark.parametrize(("raw", "expected"), CASES)
def test_normalize_long_text(raw: str | None, expected: str | None) -> None:
    assert normalize_long_text(raw) == expected


_DOUBLE_ENCODED = {"AT&amp;amp;T"}


@pytest.mark.parametrize(("raw", "_expected"), [c for c in CASES if c[0] not in _DOUBLE_ENCODED])
def test_normalize_is_idempotent(raw: str | None, _expected: str | None) -> None:
    """聚合输出与落库钩子都会调用, 二次调用必须不再变化."""
    once = normalize_long_text(raw)
    assert normalize_long_text(once) == once


def test_double_encoded_entities_decode_per_pass() -> None:
    """双重编码是唯一的非幂等输入: 上游二次转义的实体每次调用再解一层."""
    assert normalize_long_text("AT&amp;amp;T") == "AT&amp;T"
    assert normalize_long_text(normalize_long_text("AT&amp;amp;T")) == "AT&T"


_DASHES = "-" * 30
PROMO_CASES: list[tuple[str | None, str | None]] = [
    (None, None),
    ("", None),
    ("普通のあらすじです。", "普通のあらすじです。"),
    # 特集入口: 行尾与独占一行; 全角感叹号与半角都认, 前缀符号一并去掉.
    ("あらすじです。\n特集「人妻NTR」はこちら！", "あらすじです。"),
    # 同一行出现「特集…はこちら」整行删除 (行内前后的文字一并去掉).
    # 单行简介: 只删从「特集」起的宣传部分, 之前的正文保留; 整行都是宣传才清空.
    ("あらすじです。 ▼特集 巨乳作品一覧はこちら!", "あらすじです。"),
    ("▼特集 巨乳作品一覧はこちら!", None),
    # 正文里出现「特集…はこちら」字样但不在行首 / 标点之后, 不当宣传.
    ("この特集はこちらの企画の続きです。", "この特集はこちらの企画の続きです。"),
    ("あらすじです。\n特集A はこちら ※期間限定\n続きです。", "あらすじです。\n\n続きです。"),
    # 横线框关键词只认明确的宣传词: 「詳細」「終了」「配信」之类的正文词不触发.
    (
        f"本編。\n{_DASHES}\n詳細は終了後に配信される期間\n{_DASHES}\nおまけ",
        f"本編。\n{_DASHES}\n詳細は終了後に配信される期間\n{_DASHES}\nおまけ",
    ),
    # 中文机翻版 (取自 DMM 旧 NFO 真实简介): 配信声明与其后的特辑入口整段去掉.
    (
        "而，经理介入了…！ *根据分发方式，内容可能会有所不同。 特辑 点击这里查看《ATTACKERS》，这里充满了最新作品和促销商品等精彩信息！",
        "而，经理介入了…！",
    ),
    (
        "续像谎言一样做爱！ * 根据分发方式，内容可能会有所不同。特别特辑 点击这里，进入「HHH品牌商店」，这里充满了超值优惠！",
        "续像谎言一样做爱！",
    ),
    (
        "无情地射入你的阴道…*根据交付方式，录制的内容可能会有所不同。 特辑：点此进入「【精选】KMP Store 2号店」！",
        "无情地射入你的阴道…",
    ),
    (
        "会儿也想发生性关系。*内容可能会因发行而异。方法。 特色实时聊天享受与年轻妻子和成熟女性聊天的乐趣！点击这里，进入「Manji GROUP品牌店」！",
        "会儿也想发生性关系。",
    ),
    ("拒的克制快感之中… * 根据分发方式，内容可能会有所不同。", "拒的克制快感之中…"),
    (
        "色情小说一样探索了… *内容可能会根据分布方法而有所不同。 特殊功能单击此处的Kawaii*，其中包含出色的交易！",
        "色情小说一样探索了…",
    ),
    # 声明之后不是宣传入口的正文保留.
    ("前半。 *根据分发方式，内容可能会有所不同。 后半仍是剧情。", "前半。  后半仍是剧情。"),
    # 活动结束通知 (「特典」被译成「特权」/「奖金」, 横线被打散).
    (
        "不会进行单独联系。 * 特权信息等详情请点击此处---------------------------------------------------- - ----------------------------------------* 内容可能因分发方式而异。",
        "不会进行单独联系。",
    ),
    (
        "剧情。 ------------------ -------------------- [50% OFF 促销第 2 部分] 已结束。 对于符合获得奖励视频条件的客户，奖励视频将自动添加。 添加日期和时间可能会发生变化，添加时我们不会单独通知您。 *奖金信息等详情请点击此处----------------------------------------",
        "剧情。",
    ),
    # 长横线分隔的正文 (内容不含特典 / キャンペーン等通知词) 不删.
    ("本編。\n----------\n本編B\n----------\nおまけ", "本編。\n----------\n本編B\n----------\nおまけ"),
    (f"本編。\n{_DASHES}\n本編B\n{_DASHES}\nおまけ", f"本編。\n{_DASHES}\n本編B\n{_DASHES}\nおまけ"),
    (f"本編。\n{_DASHES}\n期間限定セール実施中\n{_DASHES}\nおまけ", "本編。\n\nおまけ"),
    ("特集『ベスト』はこちら！\nあらすじです。", "あらすじです。"),
    # 配信方法声明.
    ("あらすじです。\n※配信方法によって収録内容が異なる場合があります。", "あらすじです。"),
    ("あらすじです。※ 配信方法によって収録内容が異なる場合があります。", "あらすじです。"),
    # 被一长串 - 夹住的特典 / キャンペーン通知段整段去掉, 夹住的多行内容也一并去掉.
    (
        f"あらすじです。\n{_DASHES}\n【特典映像付き】\nキャンペーン実施中！\n{_DASHES}\n続きです。",
        "あらすじです。\n\n続きです。",
    ),
    (f"{_DASHES}特典のお知らせ{_DASHES}\nあらすじです。", "あらすじです。"),
    # 三者并存, 清空后为 None.
    (
        f"特集「A」はこちら！\n※配信方法によって収録内容が異なる場合があります。\n{_DASHES}\n特典のお知らせ\n{_DASHES}",
        None,
    ),
    # 不成对的短横线与正文里的普通连字符不动; 少于十个的横线不是通知段.
    ("A-B-C と --- だけ", "A-B-C と --- だけ"),
    (f"{_DASHES} 开头没有收尾", f"{_DASHES} 开头没有收尾"),
    # 只提到「特集」但不是入口句的正文保留.
    ("特集番組のような企画です。", "特集番組のような企画です。"),
]


@pytest.mark.parametrize(("value", "expected"), PROMO_CASES)
def test_strip_promo_boilerplate(value: str | None, expected: str | None) -> None:
    assert strip_promo_boilerplate(value) == expected
    # 幂等.
    assert strip_promo_boilerplate(expected) == expected


# 反例: 这些是正文, 清洗后必须原样保留.
ZH_KEEP_CASES = [
    "本作是巨乳特辑第三弹！在这里，她用丰满的身体为你服务…",
    "美少女特集！在这里我们看到她最真实的一面。",
    "她说今天的内容可能和平时不同。之后两人在商店里约会…",
    "她的视频内容可能会让你大吃一惊而异常兴奋。",
    # 人气同人作品联动: 交代原作出处, 不是配信声明, 不删.
    "与热门同人作品合作！原版同人作品《当地的hame朋友。「深夜便利店店员A」》请点击这里！",
    "人気同人作品とコラボ！原作同人作品「地元のハメ友。「深夜のコンビニ店員A」」はこちら！",
    # 只提到活动 / 括注的正文.
    "活动期间她每天都去海边。后来发现自己不符合参赛资格。",
    "故事从 2024 年开始。（从小她就很怕黑）",
    # 正文里提到著作 / 制作的句子.
    "她的父亲是制作著作权纠纷的律师。",
]


@pytest.mark.parametrize("value", ZH_KEEP_CASES)
def test_strip_promo_keeps_chinese_body_text(value: str) -> None:
    assert strip_promo_boilerplate(value) == value


# 真实旧 NFO 里的中文机翻变体 (S: 盘 DMM 单集).
ZH_REMOVE_CASES = [
    (
        "人发现了我的企图。※根据送信方法收录内容有不同的情况。特集实况聊天与年轻妻子·熟女享受的人妻聊天！最新作和打折商品",
        "人发现了我的企图。",
    ),
    (
        "的女职员玩弄腿！！※根据送信方法收录内容有不同的情况。特集最新作和打折商品等，满载优惠信息的「本中」在这里！",
        "的女职员玩弄腿！！",
    ),
    ("如此… * 录音内容可能因分发方式而异。特色实时聊天 已婚妇女与年轻妻子和成熟女性聊天！点击这里查看", "如此…"),
    ("结尾。 *内容可能取决于分布方法。", "结尾。"),
    ("结尾。 *录音内容根据交付方式的不同，可能会有所不同。", "结尾。"),
    (
        "体逐渐开始…特殊的专题现场聊天聊天愉快的已婚女性与年轻的妻子聊天！单击此处获取麦当娜（Madonna），其中包含出色的交易",
        "体逐渐开始…",
    ),
    (
        "兄弟做什么…特别的功能单击此处的SOD Create Brand Store，其中包含了最新发行和销售商品在内的巨大交易！",
        "兄弟做什么…",
    ),
    ("的Dick-特别的功能，请单击此处，以获取穆迪，其中包含出色的交易，包括最新的释放和销售项目！", "的Dick-"),
    ("！ #Chinp特别功能单击此处获取Glory Quest，其中包含出色的交易！", "！ #Chinp"),
    # 活动通知框: 活动期间…不符合活动资格 + 被打散的横线.
    (
        "剧情。 在活动期间进入专题页面。·活动期间购买的视频将成为对象。·每月视频不符合活动资格。----- -----*",
        "剧情。",
    ),
    # 同人原作入口句 + 分发日期括注.
    ("剧情。 点击这里查看同人原作《某某》！（从 2024 年 7 月 16 日开始分发）", "剧情。"),
    ("剧情。 点此查看同人原作《某某》！（从2024年7月16日开始配信）", "剧情。"),
    ("剧情。 （从 2024 年 7 月 16 日开始分发）后文。", "剧情。后文。"),
    # 没带括注的入口句, 机翻把「原作」写成「原着」(MIMK-119, Q04).
    ("与热门同人作品合作！点击这里查看同人原着《审判：被邪恶贵族堕落》！", "与热门同人作品合作！"),
    # 活动结束通知的另一种译法: 「结束了」「个别联络」「※…详细在这里」, 前后是打散的横线 (HMN-485, Q04).
    (
        "剧情…。- - - - - - - - - - - -【某某专属宣传活动】结束了。对于满足获得特惠视频条件的顾客，将在2024年1月19日"
        "(星期五)左右自动赋予已购买商品(视频)特惠视频。追加日期有前后不同的情况，追加时不进行个别联络。"
        "※优惠信息等的详细在这里- - - - - - - - - - - -※",
        "剧情…。",
    ),
    # 片商版权署名 (MKMP-605, Q129).
    ("喘息声…。\n\n『制作・著作 株式会社ケイ・エム・プロデュース』", "喘息声…。"),
    ("剧情。\n「制作・版权 KMP株式会社」", "剧情。"),
    ("剧情。\n制作・著作：株式会社某某", "剧情。"),
]


@pytest.mark.parametrize(("value", "expected"), ZH_REMOVE_CASES)
def test_strip_promo_removes_chinese_variants(value: str, expected: str) -> None:
    assert strip_promo_boilerplate(value) == expected
    assert strip_promo_boilerplate(expected) == expected


def test_strip_promo_removes_s1_coupon_notice() -> None:
    """S1 20 周年クーポン通知 (真实旧 NFO): 从【…クーポン…】标题起到行尾, 含其后的特集入口."""
    notice = (
        "【エスワン20周年記念作品20％OFFクーポン 第4弾】 『エスワン20周年記念 作品』 購入時に利用できる20%OFFクーポンをプレゼント。"
        " このキャンペーンの詳細は、特設ページでご確認ください。 【キャンペーン 注意事項】 2025年3月11日（火）の間に商品の購入が必要です"
        " 配布クーポンは対象商品の予約時には利用できません 特集 最新作やセール商品など、お得な情報満載の『エスワン』はこちら！"
    )
    assert strip_promo_boilerplate(f"あらすじです。 {notice}") == "あらすじです。"
    finished = "【エスワン20周年記念作品20％OFFクーポン 第6弾】 は終了しました。 20%OFFクーポン獲得状況はFANZAクーポンページでご確認ください。"
    assert strip_promo_boilerplate(f"あらすじです。 {finished}") == "あらすじです。"
    # 标题里出现「クーポン」但后面不是通知句式 (正文): 保留.
    body = "【クーポン券を拾った男】 彼は偶然それを見つけた。"
    assert strip_promo_boilerplate(body) == body


def test_strip_promo_removes_distribution_variant() -> None:
    value = "她最终和一位高级员工一起过夜… *内容可能有所不同取决于分配方法"
    assert strip_promo_boilerplate(value) == "她最终和一位高级员工一起过夜…"


def test_looks_repetitive() -> None:
    from amane.utils.text import looks_repetitive

    assert looks_repetitive("她走进了房间并坐了下来。" * 4)
    assert not looks_repetitive("她走进了房间。然后坐了下来。最后离开了。")
    assert not looks_repetitive(None) and not looks_repetitive("")


TITLE_CASES: list[tuple[str | None, str, str | None]] = [
    ("CJOD-149 美人教師の誘惑", "CJOD-149", "美人教師の誘惑"),
    ("cjod-149 美人教師の誘惑", "CJOD-149", "美人教師の誘惑"),
    ("CJOD149 美人教師の誘惑", "CJOD-149", "美人教師の誘惑"),
    ("CJOD 149　美人教師の誘惑", "CJOD-149", "美人教師の誘惑"),
    ("CJOD-0149 美人教師の誘惑", "CJOD-149", "美人教師の誘惑"),
    ("SSIS-001 タイトル", "SSIS-001", "タイトル"),
    ("SSIS-1 タイトル", "SSIS-001", "タイトル"),
    ("RBD-582: 標題", "RBD-582", "標題"),
    ("RBD-582 - 標題", "RBD-582", "標題"),
    ("T28-595 びしょ濡れ", "T28-595", "びしょ濡れ"),
    ("t28595 びしょ濡れ", "T28-595", "びしょ濡れ"),
    # 不剥: 开头不是本片番号
    ("美人教師の誘惑 CJOD-149", "CJOD-149", "美人教師の誘惑 CJOD-149"),
    ("CJOD-1490 別の番号", "CJOD-149", "CJOD-1490 別の番号"),
    ("CJOD-14 別の番号", "CJOD-149", "CJOD-14 別の番号"),
    ("XCJOD-149 別の番号", "CJOD-149", "XCJOD-149 別の番号"),
    ("MIDE-443 タイトル", "CJOD-149", "MIDE-443 タイトル"),
    # 只剩番号时不清空
    ("CJOD-149", "CJOD-149", "CJOD-149"),
    ("CJOD-149 ", "CJOD-149", "CJOD-149 "),
    # 空与取不出番号结构
    (None, "CJOD-149", None),
    ("", "CJOD-149", ""),
    ("タイトル", "", "タイトル"),
    ("12345 タイトル", "12345", "12345 タイトル"),
]


@pytest.mark.parametrize(("title", "number", "expected"), TITLE_CASES)
def test_strip_number_prefix(title: str | None, number: str, expected: str | None) -> None:
    assert strip_number_prefix(title, number) == expected
    assert strip_number_prefix(expected, number) == expected  # 幂等


NOISE_CASES: list[tuple[str | None, str | None]] = [
    ("美人教師の誘惑【圧倒的4K映像でヌク！】", "美人教師の誘惑"),
    ("美人教師の誘惑 【圧倒的4K映像でヌク!】", "美人教師の誘惑"),
    ("美人教師の誘惑（BOD）", "美人教師の誘惑"),
    ("美人教師の誘惑(BOD)", "美人教師の誘惑"),
    ("美人教師の誘惑【MGSだけのおまけ映像付き+15分】", "美人教師の誘惑"),
    ("【MGSだけのおまけ映像付き】美人教師の誘惑", "美人教師の誘惑"),
    ("美人教師の誘惑【DMM独占配信】", "美人教師の誘惑"),
    ("美人教師の誘惑【先行配信】【特典映像付き】", "美人教師の誘惑"),
    ("美人教師の誘惑 [期間限定配信]", "美人教師の誘惑"),
    ("【特典付き】美人教師（BOD）の誘惑", "美人教師の誘惑"),
    # 不是促销标记的括号与正文原样保留
    ("【前編】美人教師の誘惑", "【前編】美人教師の誘惑"),
    ("美人教師の誘惑（仮）", "美人教師の誘惑（仮）"),
    ("美人教師の誘惑 4K映像でヌク", "美人教師の誘惑 4K映像でヌク"),
    ("BODYの誘惑", "BODYの誘惑"),
    ("美人教師の誘惑 BOD", "美人教師の誘惑 BOD"),
    ("配信限定の秘密【前後編】", "配信限定の秘密【前後編】"),
    ("美人教師の誘惑【FANZA限定】", "美人教師の誘惑"),
    ("美人教師の誘惑【激熱価格】【コスパ最强】", "美人教師の誘惑"),
    ("美人教師の誘惑（bod）", "美人教師の誘惑"),
    ("美人教師の誘惑【DMM独占配信】", "美人教師の誘惑"),
    # 括号里夹着别的日文字: 是标题正文, 不清
    ("前【期間限定の恋人】後", "前【期間限定の恋人】後"),
    ("彼女は（独占配信者）", "彼女は（独占配信者）"),
    ("【特典付きの夜】", "【特典付きの夜】"),
    ("美人教師（ブルーレイディスク）", "美人教師（ブルーレイディスク）"),
    # 清完为空时保持原样
    ("【圧倒的4K映像でヌク！】", "【圧倒的4K映像でヌク！】"),
    (None, None),
    ("", ""),
]


@pytest.mark.parametrize(("title", "expected"), NOISE_CASES)
def test_strip_title_noise_defaults(title: str | None, expected: str | None) -> None:
    assert strip_title_noise(title, DEFAULT_TITLE_NOISE_PATTERNS) == expected
    assert strip_title_noise(expected, DEFAULT_TITLE_NOISE_PATTERNS) == expected  # 幂等


@pytest.mark.parametrize(
    ("title", "patterns", "expected"),
    [
        ("題名【自分用】", [r"【自分用】"], "題名"),
        ("題名【自分用】", [], "題名【自分用】"),
        ("題名【自分用】", ["", "  "], "題名【自分用】"),
        # 非法正则被忽略, 其余照常
        ("題名【自分用】", ["(", r"【自分用】"], "題名"),
    ],
)
def test_strip_title_noise_custom_patterns(title: str, patterns: list[str], expected: str) -> None:
    assert strip_title_noise(title, patterns) == expected
