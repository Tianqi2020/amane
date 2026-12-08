"""normalize_long_text 表测试."""

from __future__ import annotations

import pytest

from amane.utils.text import normalize_long_text, strip_promo_boilerplate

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
