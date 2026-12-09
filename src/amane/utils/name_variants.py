"""名字写法变体: 同一个名字因写成平假名 / 片假名 / 罗马字 / 汉字而成为多个条目时, 认出它们是候选重名.

只给「可能是同一个」的依据与把握度, 不做合并决定; 调用方 (分类重名查重) 一律把这类组交人工确认.
纯函数, 无第三方依赖, 与具体名字无关: 靠假名→罗马字的 Hepburn 表和一组写法归一规则, 不是名单.

依据类型 (``VariantEvidence.kind``) 与把握度口径:

=================  ======  =====================================================
kind               把握度  含义
=================  ======  =====================================================
``KANA``           0.9     平假名 / 片假名 / 半角片假名 / 长音符号写法不同, 读音字面相同
``ROMAJI``         0.8     罗马字与假名对应, 或两个罗马字写法只差长音 / 训令式 / 促音 / 拨音
``ROMAJI``         0.7     同上, 但需要把姓名两段前后颠倒才对上 (``detail == "order"``)
``READING:<来源>`` 0.7     汉字名字靠外部给出的读音 (如 r18dev 的 name_kana) 对上
=================  ======  =====================================================

汉字读音不推断; 由 :class:`ReadingSource` 提供 (见 ``crawlers/r18dev/readings.py``), 查不到就没有这类依据.
只含拉丁字母的两个名字仅大小写 / 空格 / 标点不同不算依据 (``match_key`` 已管).
"""

import re
import unicodedata
from collections.abc import Collection, Mapping
from dataclasses import dataclass
from typing import Protocol

from .name_key import match_key

__all__ = [
    "KANA",
    "READING_PREFIX",
    "ROMAJI",
    "Reading",
    "ReadingSource",
    "VariantEvidence",
    "evidence_reason",
    "has_kana",
    "kana_fold",
    "kana_key",
    "romaji_keys",
    "variant_matches",
]

KANA = "KANA"
ROMAJI = "ROMAJI"
READING_PREFIX = "READING:"

CONFIDENCE_KANA = 0.9
CONFIDENCE_ROMAJI = 0.8
CONFIDENCE_ROMAJI_ORDER = 0.7
CONFIDENCE_READING = 0.7


@dataclass(frozen=True, slots=True)
class VariantEvidence:
    """两个名字可能是同一个的一条依据."""

    kind: str
    """``KANA`` / ``ROMAJI`` / ``READING:<来源>``."""
    confidence: float
    detail: str = ""
    """``order``: 只差姓名顺序."""


@dataclass(frozen=True, slots=True)
class Reading:
    """某个名字 (通常是汉字写法) 的外部读音."""

    name: str
    source: str
    kana: str | None = None
    romaji: str | None = None


class ReadingSource(Protocol):
    """读音来源: 给一批名字, 返回查得到读音的那些 (名字 → 读音); 来源不可用时返回空."""

    async def readings(self, names: Collection[str]) -> Mapping[str, Reading]: ...


# ---------------------------------------------------------------- 假名折叠

_HIRAGANA = re.compile("[ぁ-ゖゝゞ]")
_KATAKANA_CHAR = "ァ-ヺヽヾ"
_DASH_AFTER_KANA = re.compile(f"(?<=[{_KATAKANA_CHAR}ー])[\\-‐‑‒–—―─━−ｰ]")
_HAS_KANA = re.compile("[ぁ-ゖゝゞァ-ヺヽヾｦ-ﾟ]")
_HAS_HAN = re.compile("[㐀-鿿豈-﫿]")


def has_kana(name: str) -> bool:
    """名字里有平假名、片假名 (含半角)."""
    return _HAS_KANA.search(name) is not None


def kana_fold(name: str) -> str:
    """平假名转片假名; 半角片假名经 NFKC 转全角; 假名后面各种横线 / 破折号统一成长音符号「ー」.

    只动假名和假名后的长音符号写法, 汉字与拉丁字母原样 (全角拉丁字母经 NFKC 变半角).
    幂等.
    """
    text = unicodedata.normalize("NFKC", name)
    text = _HIRAGANA.sub(lambda m: chr(ord(m.group()) + 0x60), text)
    return _DASH_AFTER_KANA.sub("ー", text)


def kana_key(name: str) -> str:
    """假名写法的比对键: ``match_key(kana_fold(name))``, 平假名 / 片假名 / 空格 / 标点不同的写法键相同."""
    return match_key(kana_fold(name))


# ---------------------------------------------------------------- 假名 → Hepburn

# fmt: off
_BASE = {
    "ア": "a", "イ": "i", "ウ": "u", "エ": "e", "オ": "o",
    "カ": "ka", "キ": "ki", "ク": "ku", "ケ": "ke", "コ": "ko",
    "サ": "sa", "シ": "shi", "ス": "su", "セ": "se", "ソ": "so",
    "タ": "ta", "チ": "chi", "ツ": "tsu", "テ": "te", "ト": "to",
    "ナ": "na", "ニ": "ni", "ヌ": "nu", "ネ": "ne", "ノ": "no",
    "ハ": "ha", "ヒ": "hi", "フ": "fu", "ヘ": "he", "ホ": "ho",
    "マ": "ma", "ミ": "mi", "ム": "mu", "メ": "me", "モ": "mo",
    "ヤ": "ya", "ユ": "yu", "ヨ": "yo",
    "ラ": "ra", "リ": "ri", "ル": "ru", "レ": "re", "ロ": "ro",
    "ワ": "wa", "ヰ": "i", "ヱ": "e", "ヲ": "o", "ン": "n",
    "ガ": "ga", "ギ": "gi", "グ": "gu", "ゲ": "ge", "ゴ": "go",
    "ザ": "za", "ジ": "ji", "ズ": "zu", "ゼ": "ze", "ゾ": "zo",
    "ダ": "da", "ヂ": "ji", "ヅ": "zu", "デ": "de", "ド": "do",
    "バ": "ba", "ビ": "bi", "ブ": "bu", "ベ": "be", "ボ": "bo",
    "パ": "pa", "ピ": "pi", "プ": "pu", "ペ": "pe", "ポ": "po",
    "ヴ": "vu", "ヷ": "va", "ヸ": "vi", "ヹ": "ve", "ヺ": "vo",
    "ァ": "a", "ィ": "i", "ゥ": "u", "ェ": "e", "ォ": "o",
    "ヮ": "wa", "ヵ": "ka", "ヶ": "ke",
}
# fmt: on
"""单个假名 (含小写假名单独出现时按原音)."""

# fmt: off
_COMBO = {
    # 外来语: 前一个假名 + 小写假名
    "ティ": "ti", "ディ": "di", "トゥ": "tu", "ドゥ": "du", "テュ": "tyu", "デュ": "dyu",
    "ファ": "fa", "フィ": "fi", "フェ": "fe", "フォ": "fo", "フュ": "fyu",
    "ヴァ": "va", "ヴィ": "vi", "ヴェ": "ve", "ヴォ": "vo", "ヴュ": "vyu",
    "ウィ": "wi", "ウェ": "we", "ウォ": "wo", "ウァ": "wa",
    "シェ": "she", "ジェ": "je", "チェ": "che", "スィ": "si", "ズィ": "zi",
    "ツァ": "tsa", "ツィ": "tsi", "ツェ": "tse", "ツォ": "tso",
    "イェ": "ye", "クァ": "kwa", "クィ": "kwi", "クェ": "kwe", "クォ": "kwo",
    "グァ": "gwa", "ホゥ": "hu", "キェ": "kye", "ニェ": "nye", "ヒェ": "hye",
}
# fmt: on
_SMALL_YOON = {"ャ": "a", "ュ": "u", "ョ": "o"}
# fmt: off
_YOON_BASE = {  # 拗音: い段假名去掉 i 的辅音部分 (し / ち / じ / ぢ 用 Hepburn 写法)
    "キ": "ky", "ギ": "gy", "シ": "sh", "ジ": "j", "チ": "ch", "ヂ": "j", "ニ": "ny", "ヒ": "hy",
    "ビ": "by", "ピ": "py", "ミ": "my", "リ": "ry", "ヴ": "vy",
}
# fmt: on

_LATIN_WORD = re.compile(r"[A-Za-z]")


def _kana_to_hepburn(katakana: str) -> str | None:
    """全是 (片) 假名 / 长音符号 / 分隔符的名字转 Hepburn 小写罗马字 (分隔符保留成空格); 含别的字符返回 None."""
    out: list[str] = []
    geminate = False
    i = 0
    while i < len(katakana):
        ch = katakana[i]
        pair = katakana[i : i + 2]
        if ch in " 　・·･·・　":
            out.append(" ")
            i += 1
            continue
        if ch == "ー":
            vowels = [c for c in "".join(out)[::-1] if c in "aiueo"]
            if not out or not vowels:
                return None
            out.append(vowels[0])
            i += 1
            continue
        if ch == "ッ":
            geminate = True
            i += 1
            continue
        syllable: str | None
        if pair in _COMBO:
            syllable, step = _COMBO[pair], 2
        elif ch in _YOON_BASE and pair[1:] in _SMALL_YOON:
            syllable, step = _YOON_BASE[ch] + _SMALL_YOON[pair[1:]], 2
        elif ch in _BASE:
            syllable, step = _BASE[ch], 1
        else:
            return None
        if geminate:
            syllable = ("t" if syllable.startswith("ch") else syllable[0]) + syllable
            geminate = False
        out.append(syllable)
        i += step
    return "".join(out) if not geminate else None


# ---------------------------------------------------------------- 罗马字归一

_SEPARATORS = re.compile(r"[\s\-‐‑–—―_.,'’`´・·･/]+")
_LONG = re.compile(r"ou|oo|oh(?![aiueo])|uu|ei|ee|aa|ii")
_DOUBLED = re.compile(r"([a-z])\1+")


def _fold_romaji(text: str) -> str:
    """罗马字的归一键: 长音 / 训令式 / 促音 / 拨音 / v、l 的常见写法差异折叠到同一个写法. 输入已小写、无分隔符."""
    text = _LONG.sub(lambda m: m.group()[0], text)
    text = re.sub(r"(?:sy|sh)(?=[aueo])", "sh", text)
    text = re.sub(r"(?:ty|cy)(?=[aueo])", "ch", text)
    text = re.sub(r"(?:zy|jy|dy)(?=[aueo])", "j", text)
    text = re.sub(r"si", "shi", text)
    text = re.sub(r"(?<!c)ti", "chi", text)
    text = re.sub(r"tu", "tsu", text)
    text = re.sub(r"(?<![cs])hu", "fu", text)
    text = text.replace("tch", "ch")
    text = re.sub(r"zi", "ji", text)
    text = re.sub(r"n(?=[bpm])", "m", text)
    text = text.replace("v", "b").replace("l", "r")
    return _DOUBLED.sub(r"\1", text)


def _segments(name: str) -> list[str]:
    """按空格 / 中点把姓名分段."""
    return [part for part in re.split(r"[\s　・·･·・]+", name.strip()) if part]


def _segment_romaji(segment: str) -> str | None:
    """一段名字的归一罗马字; 含汉字或别的字符返回 None."""
    folded = kana_fold(segment)
    if _HAS_HAN.search(folded):
        return None
    if has_kana(folded):
        raw = _kana_to_hepburn(folded)
        if raw is None:
            return None
    else:
        raw = unicodedata.normalize("NFKD", folded)
        raw = "".join(c for c in raw if not unicodedata.combining(c))
        if not _LATIN_WORD.search(raw):
            return None
    cleaned = _SEPARATORS.sub("", raw.casefold())
    if not cleaned.isascii() or not cleaned.isalnum():
        return None
    return _fold_romaji(cleaned)


def _ordered_keys(name: str) -> tuple[str, str | None] | None:
    """(顺序键, 两段颠倒后的键); 不能转罗马字返回 None. 不是恰好两段时颠倒键为 None."""
    parts = _segments(name)
    if not parts:
        return None
    romaji = [_segment_romaji(part) for part in parts]
    if any(r is None for r in romaji):
        return None
    straight = "".join(r for r in romaji if r)
    swapped = "".join(reversed([r for r in romaji if r])) if len(romaji) == 2 else None
    return straight, swapped if swapped != straight else None


def romaji_keys(name: str) -> set[str]:
    """名字的罗马字归一键集合: 假名 (平 / 片) 按 Hepburn 转罗马字, 拉丁字母名字直接归一, 再折叠常见写法差异.

    折叠的差异: 长音 (ou / oo / oh / ō / uu / ū / ei / ē), 训令式与 Hepburn (shi / si, chi / ti, tsu / tu, fu / hu,
    ji / zi, sha / sya), 促音双写, 拨音 n / m (b p m 前) 与 ``n'``, 去空格 / 连字符 / 中点, 大小写, v / b, l / r.
    名字恰好分成两段 (空格或中点) 时, 再加一个前后颠倒的键 (姓 名 / 名 姓). 含汉字或无法转写的名字返回空集合.
    """
    keys = _ordered_keys(name)
    if keys is None:
        return set()
    return {key for key in keys if key}


# ---------------------------------------------------------------- 依据

_REASONS = {
    KANA: "平假名/片假名写法不同",
    ROMAJI: "罗马字与假名对应",
}


def evidence_reason(evidence: VariantEvidence) -> str:
    """依据的中文说明 (审核页的原因文字)."""
    if evidence.kind.startswith(READING_PREFIX):
        return f"读音对应（来源 {evidence.kind.removeprefix(READING_PREFIX)}）"
    base = _REASONS.get(evidence.kind, evidence.kind)
    return f"{base}（姓名顺序不同）" if evidence.detail == "order" else base


def _reading_keys(name: str, readings: Mapping[str, Reading] | None) -> tuple[set[str], str | None]:
    """名字经外部读音得到的罗马字键与来源 (没有读音返回空集合)."""
    reading = readings.get(name) if readings else None
    if reading is None:
        return set(), None
    keys: set[str] = set()
    for text in (reading.kana, reading.romaji):
        if text:
            keys |= romaji_keys(text)
    return keys, reading.source


def variant_matches(a: str, b: str, readings: Mapping[str, Reading] | None = None) -> list[VariantEvidence]:
    """两个名字是同一个的依据 (没有依据返回空列表); ``match_key`` 相同的两个名字不在此列 (那一步已管).

    ``readings`` 是 :meth:`ReadingSource.readings` 取得的读音表 (名字 → 读音), 只用来给汉字名字找依据.
    """
    if a == b or match_key(a) == match_key(b):
        return []
    found: list[VariantEvidence] = []
    if has_kana(a) and has_kana(b) and kana_key(a) == kana_key(b):
        found.append(VariantEvidence(KANA, CONFIDENCE_KANA))
    ka, kb = _ordered_keys(a), _ordered_keys(b)
    if ka is not None and kb is not None and not any(e.kind == KANA for e in found):
        if ka[0] == kb[0]:
            found.append(VariantEvidence(ROMAJI, CONFIDENCE_ROMAJI))
        elif (ka[1] is not None and ka[1] == kb[0]) or (kb[1] is not None and kb[1] == ka[0]):
            found.append(VariantEvidence(ROMAJI, CONFIDENCE_ROMAJI_ORDER, "order"))
    ra, source_a = _reading_keys(a, readings)
    rb, source_b = _reading_keys(b, readings)
    own_a, own_b = romaji_keys(a), romaji_keys(b)
    source = source_a or source_b
    if source is not None and ((ra | own_a) & (rb | own_b)) and not (own_a & own_b):
        found.append(VariantEvidence(f"{READING_PREFIX}{source}", CONFIDENCE_READING))
    return found
