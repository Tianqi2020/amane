"""(fork) 打码还原的防填错规则: 哪些符号不是打码, 哪些字即使词表能填也不该填. 纯函数.

原则: 拿不准就保留打码. ``text`` 一律是去掉空白、逐字归一后的比对文本 (``unmask._compact``), ``breaks`` 是原值里前面有空白的下标.
来源写明原文、同片证据与人工判定不经过这里.
"""

from __future__ import annotations

import re
from collections.abc import Collection

_ALWAYS_BULLETS = frozenset("■□◎◆")
_MAYBE_BULLETS = frozenset("●○〇")
_SEGMENT_ENDS = frozenset("。.!?…‥♪♡♥★☆~」』】〉》〕)]}>")
_KANA = re.compile(r"[ぁ-ゖァ-ヺー]")
_WORD_CHAR = re.compile(r"[぀-ヿ一-鿿々A-Za-z]")
_HAN = re.compile(r"[一-鿿]")
_LATIN_WORD = re.compile(r"[A-Za-z]+")
_PARTICLES = frozenset("のになをがはもとへで々")
_KATAKANA_PARTICLES = frozenset("ノニナガヲハモトヘデ")
_PLACE_SUFFIXES = ("が丘", "区", "市", "町", "村", "駅", "寺", "丘", "島", "橋", "坂", "谷", "布")
_NOT_PLACE = ("市場", "布団", "駅弁")
_CODE_LEFT = re.compile(r"[A-Za-z]-$")
_CODE_RIGHT = re.compile(r"\d{2}")
_NAME_RUN = re.compile(r"[ァ-ヺー■□]+")
_SYMBOL_RUN = re.compile(r"[■□]+")
_LETTER_MASKS = frozenset("●○〇◯")

BULLET_REASON = "项目符号或强调符号, 不是打码, 原样保留"
NAME_REASON = "一个片假名词里有几处符号, 多半是专有名称, 保留打码"
WEAK_KANA_REASON = "只露出一个假名、左边不是词的边界, 保留打码"
ASK_MODEL_REASON = "只露出一个假名、左边不是词的边界: 词表不自动填, 交大模型看上下文判"
"""待审 (大模型只有一个候选也问), 不在 ``REASONS`` 里."""
ASK_REFERENCE_REASON = "词表、规则、上下文或同片证据选出了这个字, 只作参考, 交大模型判 (清单 A-32)"
"""待审 (用户 12-30, Q406): 没有来源明文时, 词表唯一 / 上下文 / 规则 / 同片证据能定的字也不直接填, 作参考交大模型判; 只有一个候选也问.
理由里带这一句 (前面可能有规则自己的说明), 认法见 ``asks_reference``; 不在 ``REASONS`` 里."""


ASK_CANDIDATE_REASON = "设置关了带推荐, 交大模型判, 不带参考 (清单 A-32)"
"""(Q406) 关了 ``unmask.lexicon_auto`` 时的待审: 只有一个候选也问大模型 (A-32「不论有几个候选都交大模型定」), 但不把它当推荐写进题面."""


def asks_reference(reason: str) -> bool:
    """这条待审理由是不是「选出的字只作参考, 交大模型判」."""
    return ASK_REFERENCE_REASON in reason


DOUBLED_REASON = "填上会出现词表里没有的叠字, 保留打码"
PLACE_REASON = "后面紧跟地名用字, 多半是地名, 保留打码"
CODE_REASON = "像型号或代号, 保留打码"
LETTER_DIGIT_REASON = "单个字母加打码再接数字, 分不出是哪个词, 保留打码"

REASONS = frozenset(
    {
        BULLET_REASON,
        NAME_REASON,
        WEAK_KANA_REASON,
        DOUBLED_REASON,
        PLACE_REASON,
        CODE_REASON,
        LETTER_DIGIT_REASON,
    }
)


def _segment_start(text: str, breaks: Collection[int], at: int) -> bool:
    if at == 0 or at in breaks or text[at - 1] in _SEGMENT_ENDS:
        return True
    return text[max(0, at - 2) : at] in ("ww", "WW")  # 「ww■待ち合わせ」


def is_bullet(text: str, breaks: Collection[int], s: int, e: int) -> bool:
    """段首的 ■ □ ◎ 是项目符号; 段首的 ● ○ 〇 在同一份文字里有两处以上也是. 段末的 ◎ 是评价记号 (「最高◎」)."""
    mask = text[s]
    if text[s:e] != mask * (e - s):
        return False
    if mask == "◎" and (e == len(text) or e in breaks or not _WORD_CHAR.match(text[e])):
        return True
    if not _segment_start(text, breaks, s):
        return False
    if mask in _ALWAYS_BULLETS:
        return True
    if mask not in _MAYBE_BULLETS:
        return False
    starts = [i for i, ch in enumerate(text) if ch == mask and (i == 0 or text[i - 1] != mask)]
    return sum(1 for i in starts if _segment_start(text, breaks, i)) >= 2


def in_symbol_name(text: str, s: int) -> bool:
    """「■ニ■シ■ラホテル」: 同一个片假名词里有两处以上的 ■ □."""
    return any(m.start() <= s < m.end() and len(_SYMBOL_RUN.findall(m.group())) >= 2 for m in _NAME_RUN.finditer(text))


def letter_before_digit(text: str, s: int, e: int) -> bool:
    """「J○2名」: 单个字母 + 打码 + 数字是被盖住一个字母的缩写, 不是算式."""
    return (
        s > 0
        and e < len(text)
        and set(text[s:e]) <= _LETTER_MASKS
        and bool(_LATIN_WORD.fullmatch(text[s - 1]))
        and not (s > 1 and _LATIN_WORD.fullmatch(text[s - 2]))
        and text[e].isdigit()
    )


def in_place_name(text: str, breaks: Collection[int], s: int, e: int) -> bool:
    """打码处在地名里: 后面紧跟地名用字, 或前面四个字内有区、市、町、村 (「新宿区●町」)."""
    rest = "" if e in breaks else text[e:]
    if rest.startswith(_PLACE_SUFFIXES) and not rest.startswith(_NOT_PLACE):
        return True
    # 「都市」「町内」不是行政区划名.
    return any(
        text[i] in "区市町村" and text[max(0, i - 1) : i + 1] != "都市" and text[i : i + 2] != "町内"
        for i in range(max(0, s - 4), s)
    )


def word_start(restored: str, s: int, e: int, word: str) -> int | None:
    """填好的文本里, 盖住 ``[s, e)`` 的 ``word`` 从哪里开始."""
    for at in range(max(0, e - len(word)), s + 1):
        if restored.startswith(word, at):
            return at
    return None


def blocked_reason(restored: str, breaks: Collection[int], s: int, e: int, word: str) -> str | None:
    """按词表 (或大模型) 把 ``[s, e)`` 填成 ``word`` 的一部分时, 不该填的理由; 可以填返回 None.

    ``WEAK_KANA_REASON`` 排在最后: 返回它说明别的几道都过了, 只差上下文判断 (可以问大模型)."""
    at = word_start(restored, s, e, word)
    if at is None:
        return None
    end = at + len(word)
    for i, j in ((s - 1, s), (e - 1, e)):
        if i >= 0 and j < len(restored) and restored[i] == restored[j] and not (at <= i and j < end):
            return DOUBLED_REASON
    rest = "" if end in breaks else restored[end:]  # 空白之后是另一个词 (「性奴● 市川」)
    if _HAN.search(restored[s:e]) and rest.startswith(_PLACE_SUFFIXES) and not rest.startswith(_NOT_PLACE):
        return PLACE_REASON
    if _LATIN_WORD.fullmatch(word) and (_CODE_LEFT.search(restored[:at]) or _CODE_RIGHT.match(rest)):
        return CODE_REASON
    visible = [i for i in range(at, end) if not s <= i < e]
    if len(visible) == 1 and _KANA.match(restored[visible[0]]) and not _word_boundary(restored, breaks, at):
        return WEAK_KANA_REASON
    return None


def _word_boundary(text: str, breaks: Collection[int], at: int) -> bool:
    if at == 0 or at in breaks:
        return True
    left = text[at - 1]
    if not _WORD_CHAR.match(left) and not left.isdigit():
        return True
    return left in _PARTICLES or left in _KATAKANA_PARTICLES


def option_reason(text: str, breaks: Collection[int], s: int, e: int, fill: str, word: str) -> str | None:
    """同 ``blocked_reason``, 给还没填的文本和候选写法."""
    return blocked_reason(text[:s] + fill + text[e:], breaks, s, e, word)
