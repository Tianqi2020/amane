"""名字写法变体: 同一个名字因写成平假名 / 片假名 / 罗马字 / 汉字而成为多个条目时, 认出它们是候选重名.

只给「可能是同一个」的依据与把握度, 不做合并决定; 调用方 (分类重名查重, 演员查重等) 一律把这类组交人工确认.
纯函数 + 一个读音来源协议, 无第三方依赖, 与具体名字无关: 靠假名→罗马字的 Hepburn 表和一组写法归一规则, 不是名单.

依据类型 (``VariantEvidence.kind``) 与把握度口径:

=================  ======  =====================================================
kind               把握度  含义
=================  ======  =====================================================
``KANA``           0.9     两边都是假名: 平假名 / 片假名 / 半角片假名 / 长音「ー」与「ウ・オ」 / ヂ・ジ / ヅ・ズ / ヲ・オ /
                           ヴ与バ行 的写法差异; 含汉字的名字则是假名部分换了平 / 片假名
``ROMAJI``         0.8     罗马字与假名对应, 或两个罗马字写法只差长音 (ou oo oh ō uu) / 训令式 (si ti tu hu zi sya) / n m
``ROMAJI``         0.7     同上, 但需要把姓名两段前后颠倒才对上 (``detail == "order"``)
``READING:<来源>`` 0.7     汉字名字靠外部给出的读音对上假名或罗马字名字 (汉字与汉字之间不靠读音配对)
=================  ======  =====================================================

刻意不折叠 (折叠就会把不同的人配成一对): 促音 (さき / さっき)、拨音 (アンナ / アナ)、ei (れいな / れな)、
双写辅音、两个假名名字之间的 ti / chi 等训令式差异 (ティナ / チナ). 训令式折叠只用在拉丁字母一侧.
汉字读音不推断; 由 :class:`ReadingSource` 提供 (见 ``crawlers/r18dev/readings.py``), 查不到就没有这类依据.
只含拉丁字母的两个名字仅大小写 / 空格 / 标点不同不算依据 (``match_key`` 已管).
"""

import re
import unicodedata
from collections.abc import Collection, Mapping, Sequence
from dataclasses import dataclass
from typing import Protocol

import structlog

from .name_key import match_key

logger = structlog.get_logger()

__all__ = [
    "KANA",
    "READING_PREFIX",
    "ROMAJI",
    "Reading",
    "ReadingSource",
    "VariantEvidence",
    "VariantGroup",
    "evidence_reason",
    "find_variant_groups",
    "has_han",
    "has_kana",
    "kana_fold",
    "kana_key",
    "latin_name_fits",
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

MAX_GROUP = 8
"""一组候选最多这么多个名字; 更大的太含糊, 按子组拆开."""
MAX_BUCKET = 40
"""同一个归一键下超过这么多个名字就不当候选 (含糊的短键), 否则两两比对太多."""


@dataclass(frozen=True, slots=True)
class VariantEvidence:
    """两个名字可能是同一个的一条依据."""

    kind: str
    """``KANA`` / ``ROMAJI`` / ``READING:<来源>``."""
    confidence: float
    detail: str = ""
    """``order``: 只差姓名顺序."""


@dataclass(frozen=True, slots=True)
class VariantGroup:
    """一组可能是同一个的名字及各类依据 (同类取最高把握度, 按把握度从高到低)."""

    names: frozenset[str]
    evidence: tuple[VariantEvidence, ...]


@dataclass(frozen=True, slots=True)
class Reading:
    """某个名字 (含汉字的写法) 的外部读音."""

    name: str
    source: str
    kana: str | None = None
    romaji: str | None = None


class ReadingSource(Protocol):
    """读音来源: 给一批含汉字的名字, 返回查得到读音的那些 (名字 → 读音列表, 来源可能给出多个读法); 来源不可用时返回空."""

    async def readings(self, names: Collection[str], *, kind: str | None = None) -> Mapping[str, Sequence[Reading]]:
        """``kind`` 是名字所属分类 (``"actor"`` / ``"director"`` 等), 来源可据此决定查哪张表或先查哪张; 不认识就忽略."""
        ...


# ---------------------------------------------------------------- 假名折叠

_HIRAGANA = re.compile("[ぁ-ゖゝゞ]")
_KATAKANA_CHAR = "ァ-ヺヽヾ"
_DASH_AFTER_KANA = re.compile(f"(?<=[{_KATAKANA_CHAR}])[\\-‐‑‒–—―─━−ｰ]+")
_HAS_KANA = re.compile("[ぁ-ゖゝゞァ-ヺヽヾｦ-ﾟ]")
_HAS_HAN = re.compile("[㐀-鿿豈-﫿]")


def has_kana(name: str) -> bool:
    """名字里有平假名、片假名 (含半角)."""
    return _HAS_KANA.search(name) is not None


def has_han(name: str) -> bool:
    """名字里有汉字."""
    return _HAS_HAN.search(name) is not None


def kana_fold(name: str) -> str:
    """平假名转片假名; 半角片假名经 NFKC 转全角; 假名后面的各种横线 / 破折号统一成长音符号「ー」(逐个替换).

    只动假名和假名后的长音符号写法, 汉字与拉丁字母原样 (全角拉丁字母经 NFKC 变半角). 幂等.
    """
    text = unicodedata.normalize("NFKC", name)
    text = _HIRAGANA.sub(lambda m: chr(ord(m.group()) + 0x60), text)
    return _DASH_AFTER_KANA.sub(lambda m: "ー" * len(m.group()), text)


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
_SPACES = " 　・·･\u00b7\u30fb"


def _kana_to_hepburn(katakana: str, *, long_mark: str) -> str | None:
    """全是 (片) 假名 / 长音符号 / 分隔符的字符串转 Hepburn 小写罗马字 (分隔符保留成空格); 含别的字符返回 None.

    ``long_mark``: ``"repeat"`` 把「ー」写成前一个元音的重复, ``"drop"`` 不写 (与拉丁字母的 ō / ū 对齐).
    """
    out: list[str] = []
    geminate = False
    i = 0
    while i < len(katakana):
        ch = katakana[i]
        pair = katakana[i : i + 2]
        if ch in _SPACES:
            out.append(" ")
            i += 1
            continue
        if ch == "ー":
            vowels = [c for c in "".join(out)[::-1] if c in "aiueo"]
            if not vowels:
                return None
            if long_mark == "repeat":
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
_LONG = re.compile(r"ou|oo|oh(?![aiueo])|uu")


def _loose(text: str) -> str:
    """罗马字的宽松键: 长音 (ou oo oh uu) 折成单个元音, n 在 b p m 前写成 m, v 写成 b, l 写成 r. 输入已小写、无分隔符."""
    text = _LONG.sub(lambda m: m.group()[0], text)
    text = re.sub(r"n(?=[bpm])", "m", text)
    return text.replace("v", "b").replace("l", "r")


def _kunrei_to_hepburn(text: str) -> str:
    """训令式 / 日本式写法折回 Hepburn (只用在拉丁字母一侧): si ti tu hu zi, sya tya zya 等."""
    text = re.sub(r"sy(?=[aueo])", "sh", text)
    text = re.sub(r"(?:ty|cy)(?=[aueo])", "ch", text)
    text = re.sub(r"(?:zy|jy|dy)(?=[aueo])", "j", text)
    text = re.sub(r"si", "shi", text)
    text = re.sub(r"(?<!c)ti", "chi", text)
    text = text.replace("tu", "tsu")
    text = re.sub(r"(?<![cs])hu", "fu", text)
    return text.replace("zi", "ji")


def _segments(name: str) -> list[str]:
    """按空格 / 中点把姓名分段."""
    return [part for part in re.split(f"[\\s{_SPACES}]+", name.strip()) if part]


@dataclass(frozen=True, slots=True)
class _Keys:
    kana_only: bool
    straight: frozenset[str]
    swapped: frozenset[str]

    @property
    def all(self) -> frozenset[str]:
        return self.straight | self.swapped


def _segment_forms(segment: str) -> tuple[bool, list[str]] | None:
    """一段名字的宽松罗马字写法 (Hepburn 一种; 拉丁字母再加训令式折回一种); 含汉字或别的字符返回 None. 第一项: 是否纯假名."""
    folded = kana_fold(segment)
    if has_han(folded):
        return None
    if has_kana(folded):
        raw = _kana_to_hepburn(folded, long_mark="drop")
        if raw is None:
            return None
        return True, [_loose(_SEPARATORS.sub("", raw.casefold()))]
    text = unicodedata.normalize("NFKD", folded)
    text = "".join(c for c in text if not unicodedata.combining(c))
    cleaned = _SEPARATORS.sub("", text.casefold())
    if not _LATIN_WORD.search(cleaned) or not cleaned.isascii() or not cleaned.isalnum():
        return None
    return False, list(dict.fromkeys([_loose(cleaned), _loose(_kunrei_to_hepburn(cleaned))]))


def _keys(name: str) -> _Keys | None:
    """名字的罗马字键 (顺序键 + 两段颠倒键); 不能转写返回 None."""
    parts = [_segment_forms(part) for part in _segments(name)]
    if not parts or any(p is None for p in parts):
        return None
    forms = [p for p in parts if p is not None]
    width = max(len(f[1]) for f in forms)
    straight: set[str] = set()
    swapped: set[str] = set()
    for mode in range(width):
        pieces = [f[1][min(mode, len(f[1]) - 1)] for f in forms]
        straight.add("".join(pieces))
        if len(pieces) == 2:
            swapped.add("".join(reversed(pieces)))
    swapped -= straight
    return _Keys(all(f[0] for f in forms), frozenset(straight), frozenset(swapped))


def romaji_keys(name: str) -> set[str]:
    """名字的罗马字归一键集合: 假名 (平 / 片) 按 Hepburn 转罗马字, 拉丁字母名字直接归一 (再加一个训令式折回 Hepburn 的键).

    折叠的差异只有: 长音 (ou / oo / oh / ō / uu / ū, 假名的「ー」), 训令式 (si ti tu hu zi sya, 仅拉丁字母一侧),
    拨音 n 在 b p m 前写成 m (含 ``n'``), 去空格 / 连字符 / 中点 / 撇号, 大小写, v / b, l / r.
    促音、拨音 n、双写辅音、ei 都不折叠 (见模块说明). 名字恰好分成两段 (空格或中点) 时, 再加前后颠倒的键.
    含汉字或无法转写的名字返回空集合.
    """
    keys = _keys(name)
    return set() if keys is None else set(keys.all)


_KANJI_THEN_KANA = re.compile(r"([^ぁ-ゖァ-ヺーｦ-ﾟ\s]+)([ぁ-ゖァ-ヺーｦ-ﾟ]{2,})")
_MIN_GIVEN_ROMAJI = 4


def latin_name_fits(name: str, latin: str) -> bool:
    """(fork) ``latin`` (两个词) 像不像 ``name`` (汉字的姓接假名的名) 的罗马字写法: 只核名 (至少 ``_MIN_GIVEN_ROMAJI`` 个字母), 姓的读音查不出来.
    只核了一半, 不能单独当依据."""
    found = _KANJI_THEN_KANA.fullmatch(name.strip())
    words = _segments(latin)
    if found is None or len(words) != 2 or not has_han(found.group(1)) or not latin.isascii():
        return False
    given = {key for key in romaji_keys(found.group(2)) if len(key) >= _MIN_GIVEN_ROMAJI}
    return any(given & romaji_keys(word) for word in words)


def _strict_kana(name: str) -> str | None:
    """纯假名名字的严格键: Hepburn, 「ー」写成元音重复, ou 与 oo 视为同一写法, v 写成 b, n 在 b p m 前写成 m; 否则 None."""
    folded = kana_fold(name)
    if has_han(folded) or not has_kana(folded):
        return None
    raw = _kana_to_hepburn(folded, long_mark="repeat")
    if raw is None:
        return None
    text = _SEPARATORS.sub("", raw.casefold()).replace("ou", "oo")
    return re.sub(r"n(?=[bpm])", "m", text).replace("v", "b")


def kana_key(name: str) -> str:
    """假名写法的比对键. 纯假名名字取严格的 Hepburn 键 (平 / 片假名、「ー」与ウ・オ长音、ヂ・ジ、ヅ・ズ、ヲ・オ、
    ヴ与バ行 写法不同的键相同; 促音、拨音、小写假名不同的键不同); 含汉字等的名字取 ``match_key(kana_fold(name))``."""
    return _strict_kana(name) or match_key(kana_fold(name))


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


def _reading_keys(readings: Sequence[Reading]) -> list[tuple[str, _Keys]]:
    """读音转成 (来源, 罗马字键)."""
    found: list[tuple[str, _Keys]] = []
    for reading in readings:
        for text in (reading.kana, reading.romaji):
            keys = _keys(text) if text else None
            if keys is not None:
                found.append((reading.source, keys))
    return found


def variant_matches(a: str, b: str, readings: Mapping[str, Sequence[Reading]] | None = None) -> list[VariantEvidence]:
    """两个名字是同一个的依据 (没有依据返回空列表); ``match_key`` 相同的两个名字不在此列 (那一步已管).

    ``readings`` 是 :meth:`ReadingSource.readings` 取得的读音表 (名字 → 读音列表), 只给「没有自身罗马字键 (含汉字)」
    的那一边找依据, 另一边必须是假名或拉丁字母名字: 两个汉字名字不靠读音配对 (同音异字常是不同的人).
    """
    if a == b or match_key(a) == match_key(b):
        return []
    found: list[VariantEvidence] = []
    ka, kb = _keys(a), _keys(b)
    if has_kana(a) and has_kana(b) and kana_key(a) == kana_key(b):
        found.append(VariantEvidence(KANA, CONFIDENCE_KANA))
    elif ka is not None and kb is not None and not (ka.kana_only and kb.kana_only):
        if ka.straight & kb.straight:
            found.append(VariantEvidence(ROMAJI, CONFIDENCE_ROMAJI))
        elif (ka.swapped & kb.straight) or (kb.swapped & ka.straight):
            found.append(VariantEvidence(ROMAJI, CONFIDENCE_ROMAJI_ORDER, "order"))
    if not found and readings:
        for han, own, other in ((a, ka, kb), (b, kb, ka)):
            if own is not None or other is None:
                continue
            for source, keys in _reading_keys(readings.get(han, ())):
                if keys.all & other.all:
                    found.append(VariantEvidence(f"{READING_PREFIX}{source}", CONFIDENCE_READING))
                    break
            if found:
                break
    return found


# ---------------------------------------------------------------- 分组


def find_variant_groups(
    names: Sequence[str],
    readings: Mapping[str, Sequence[Reading]] | None = None,
    *,
    max_group: int = MAX_GROUP,
    max_bucket: int = MAX_BUCKET,
    weights: Mapping[str, int] | None = None,
) -> list[VariantGroup]:
    """在一批名字里找出写法变体候选组 (每组至少 2 个名字, 附依据). 纯函数, 不碰数据库.

    先按假名键与罗马字键 (含读音换来的键) 分桶, 桶内两两用 :func:`variant_matches` 确认.
    假名 / 罗马字依据把名字连成组. 读音依据只产出「汉字名字 + 一个代表名」的两人组: 代表名取读音对得上的非汉字名字里,
    优先含假名的, 再按 ``weights`` (如影片数, 大的优先) 与字典序确定; 不做超集、不把多个散名并成一组、不把两个汉字名字连起来
    (用户对这对点「不是同一个」, 也不会压掉对应的假名组).
    组超过 ``max_group`` 时按桶 (KANA / ROMAJI 子组) 拆开提交, 拆不开的丢弃并记日志.
    桶的 ``max_bucket`` 上限只数非汉字名字 (汉字对汉字本不配对, 同音汉字再多也不算含糊).
    """
    unique = list(dict.fromkeys(names))
    buckets: dict[str, set[str]] = {}
    for name in unique:
        keys = _keys(name)
        found = {f"r:{key}" for key in keys.all} if keys is not None else set()
        if has_kana(name):
            found.add(f"k:{kana_key(name)}")
        for reading in (readings or {}).get(name, ()):
            for _source, rkeys in _reading_keys([reading]):
                found |= {f"r:{key}" for key in rkeys.all}
        for key in found:
            buckets.setdefault(key, set()).add(name)

    cache: dict[frozenset[str], list[VariantEvidence]] = {}

    def evidence_of(first: str, second: str) -> list[VariantEvidence]:
        pair = frozenset((first, second))
        if pair not in cache:
            cache[pair] = variant_matches(first, second, readings)
        return cache[pair]

    parent: dict[str, str] = {}

    def find(name: str) -> str:
        while parent.setdefault(name, name) != name:
            parent[name] = parent[parent[name]]
            name = parent[name]
        return name

    reading_links: dict[str, set[str]] = {}
    skipped_buckets = 0
    for members in buckets.values():
        if len(members) < 2:
            continue
        hans = sorted(name for name in members if _keys(name) is None and not has_kana(name))
        others = sorted(members.difference(hans))
        if len(others) > max_bucket:
            skipped_buckets += 1
            continue
        pairs = [(first, second) for index, first in enumerate(others) for second in others[index + 1 :]]
        pairs += [(han, other) for han in hans for other in others]
        for first, second in pairs:
            found = evidence_of(first, second)
            if any(not e.kind.startswith(READING_PREFIX) for e in found):
                parent[find(first)] = find(second)
            elif found:
                han, other = (first, second) if _keys(first) is None else (second, first)
                reading_links.setdefault(han, set()).add(other)
    if skipped_buckets:
        logger.info("name variants: oversized buckets skipped", buckets=skipped_buckets, max_bucket=max_bucket)

    components: dict[str, set[str]] = {}
    for name in list(parent):
        components.setdefault(find(name), set()).add(name)
    groups: set[frozenset[str]] = set()
    dropped = 0
    for component in components.values():
        if len(component) < 2:
            continue
        if len(component) <= max_group:
            groups.add(frozenset(component))
            continue
        subs = {frozenset(m & component) for m in buckets.values() if 2 <= len(m & component) <= max_group}
        subs = {s for s in subs if not any(s < other for other in subs)}
        if not subs:
            dropped += 1
        groups.update(subs)
    for han, others in reading_links.items():
        representative = min(others, key=lambda name: (not has_kana(name), -(weights or {}).get(name, 0), name))
        groups.add(frozenset((han, representative)))
    if dropped:
        logger.info("name variants: oversized groups dropped", groups=dropped, max_group=max_group)

    result: list[VariantGroup] = []
    for group in groups:
        best: dict[str, VariantEvidence] = {}
        members = sorted(group)
        for index, first in enumerate(members):
            for second in members[index + 1 :]:
                for item in evidence_of(first, second):
                    if item.kind not in best or item.confidence > best[item.kind].confidence:
                        best[item.kind] = item
        if best:
            result.append(VariantGroup(group, tuple(sorted(best.values(), key=lambda e: (-e.confidence, e.kind)))))
    return sorted(result, key=lambda g: sorted(g.names))
