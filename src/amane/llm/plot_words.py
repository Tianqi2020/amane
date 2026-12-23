"""(fork) 本机翻译模型固定译错的词: 送翻译之前换成意思相同、它译得对的日文写法.

只改发给模型的文字, 原文、缓存与译文记录不变. 收录标准: 全库同一个词反复译成同一个明显不对的意思; 逐词在受影响的影片上试过换写后译对.
"""

from __future__ import annotations

import re
from dataclasses import dataclass

__all__ = ["maker_names", "plain_words"]


@dataclass(frozen=True, slots=True)
class _Word:
    pattern: re.Pattern[str]
    plain: str
    context: re.Pattern[str] | None = None
    """全文要出现它才换 (同一个词在别的上下文里本来就译得对)."""


_HUSBANDS_SIDE = re.compile(
    "夫の[実義]?[父母親]|夫の実家|旦那の[父母実]|(?:息子|倅)の(?:嫁|留守|出世|立場)|嫁いで|息子[がは]?[居い]ない|姑|舅|美嫁|嫁・"
)
"""写明是丈夫的父母. 单说「嫁」「息子」不算: 「嫁」也指自己的妻子, 那时是妻子的父母."""

_WITH_HER_IN_LAWS = re.compile("夫の[実義]?[父母親]|夫の実家|義[父母]|姑|舅")

_WORDS: tuple[_Word, ...] = (
    _Word(re.compile("円光"), "援助交際"),
    _Word(re.compile("ヤリマン"), "尻軽女"),
    _Word(re.compile("デリヘル嬢"), "出張風俗嬢"),
    _Word(re.compile("デリヘル"), "出張風俗"),
    _Word(re.compile("ノースキン"), "コンドームなし"),
    _Word(re.compile("手マン"), "指責め"),
    _Word(re.compile("ごっくん"), "精飲"),
    _Word(re.compile("クスコ"), "膣鏡"),
    _Word(re.compile("メイドリフレ"), "メイドマッサージ店"),
    _Word(re.compile("(?<![ァ-ヺー])リフレ(?![ァ-ヺー])"), "マッサージ店"),
    _Word(re.compile("緊縛解禁"), "初めての緊縛"),
    _Word(re.compile("駅弁(?!当)"), "抱え上げ体位"),
    _Word(re.compile("(?<![晩日年夜夢途最間])中イキ"), "膣イキ"),
    _Word(re.compile("完全着衣"), "着衣のまま"),
    _Word(re.compile("メンズエステ嬢"), "メンズエステの女性スタッフ"),
    _Word(re.compile("ノドイキ"), "喉での絶頂"),
    _Word(re.compile("円女交際"), "援助交際"),
    _Word(re.compile("老害"), "迷惑な老人"),
    _Word(re.compile("拘束椅子"), "拘束用の椅子"),
    _Word(re.compile("(?<![ァ-ヺー])レイヤー界"), "コスプレ界"),
    _Word(re.compile("(?<![の々一-鿿])嫁・"), "息子の嫁・", _WITH_HER_IN_LAWS),  # 后接人名时会译成「岳母」
    _Word(re.compile("(?<!夫の)義父"), "夫の父", _HUSBANDS_SIDE),
    _Word(re.compile("(?<!夫の)義母"), "夫の母", _HUSBANDS_SIDE),
)


_MAKERS: tuple[_Word, ...] = (
    _Word(re.compile("(?<![ァ-ヺー])プレステージ(?![ァ-ヺー])"), "Prestige"),
    _Word(re.compile("(?<![ァ-ヺー])ムーディーズ(?![ァ-ヺー])"), "MOODYZ"),
    _Word(re.compile("(?<![ァ-ヺー])ディープス(?![ァ-ヺー])"), "Deep's"),
    _Word(re.compile("(?<![ァ-ヺー])ダスッ[！!]"), "Das"),
    _Word(re.compile("溜池ゴロー"), "Tameike Goro"),
    # 也是普通词 (「会社のマドンナ」): 只认当公司名用的写法
    _Word(
        re.compile(
            "(?<![ァ-ヺー])マドンナ(?=[のへ]?専属|から|より|史上|が贈る|[へに]?移籍|[）)×])|(?<=[×（(])マドンナ(?![ァ-ヺー])"
        ),
        "MADONNA",
    ),
)
"""片商名: 片假名写法会被音译或当成普通词, 换成片库里的展示名."""


def maker_names(text: str) -> str:
    """把 ``text`` 里的片商名换成片库里的拉丁字母写法; 影片简介与演员简介都用."""
    return _apply(_MAKERS, text)


def plain_words(text: str) -> str:
    """把 ``text`` 里固定译错的词 (含片商名) 换成译得对的写法."""
    return _apply(_WORDS, maker_names(text))


def _apply(words: tuple[_Word, ...], text: str) -> str:
    for word in words:
        if word.context is None or word.context.search(text):
            text = word.pattern.sub(word.plain, text)
    return text
