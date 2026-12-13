"""外挂字幕的语言判定: 只读字幕正文的前若干 KB, 判成中文、日文、其它或读不出.

中字标签的唯一依据 (文件名里的「中字」「-C」不算): 存在关联的外挂字幕, 且正文判为中文.
本模块只做字节 / 文本层的纯计算, 磁盘读取与关联字幕的发现在 `library/subtitle_judgement.py`.
改任何规则或阈值时 ``SUBTITLE_RULE_VERSION`` 手动加一: 判定记录按它决定是否沿用.
"""

from __future__ import annotations

import codecs
import re
import unicodedata
from dataclasses import dataclass
from enum import StrEnum

#: 判定规则版本: 改规则或阈值时手动加一, 库里已有的判定记录随之作废重判.
SUBTITLE_RULE_VERSION = 3
#: 读字幕正文的字节上限; 文件更大时只取开头, 末尾被截断的多字节字符按未完成处理.
SUBTITLE_READ_LIMIT_BYTES = 64 * 1024
#: 去掉标记后的文字 (字母类字符) 少于此数无从判定, 记为「其它」.
MIN_LETTER_COUNT = 20
#: 汉字占文字的比例达到此值判为中文 (含双语字幕里汉字比英文字母少的情形); 同时必须有中文特有字.
HAN_RATIO_CHINESE = 0.20
#: 只在中文里用 (简体常用字, 以及日文不用的繁体字) 的字. 日文汉字与中文共用的字不放进来.
ZH_ONLY_CHARS = frozenset("们們这這吗嗎呢吧么麼沒个你她哪怎咱啥给还让讓说說")
#: 汉字数不少于此值才看特有字信号.
MIN_HAN_FOR_ZH_ONLY = 20
#: 正文文字 (去掉样式行与时间轴后) 不少于此数才用特有字快捷判定; 短文本一律走完整的假名比 / 汉字比判定.
MIN_LETTERS_FOR_ZH_ONLY = 200
#: 至少命中几种不同的特有字才算信号 (日文里偶尔出现的单个字重复多次不够).
MIN_ZH_ONLY_DISTINCT = 2
#: 特有字占汉字的比例达到此值判为中文, 优先于假名比 (中日双语字幕里假名比会很高).
ZH_ONLY_RATIO_CHINESE = 0.02
#: UTF-8 解码出替换字符的比例不超过此值时容错, 仍按 UTF-8 (少量坏字节不该让整份回落到别的编码).
UTF8_BAD_RATIO_TOLERATED = 0.001
#: 假名占文字的比例达到此值判为日文, 优先于汉字比例 (日文也有大量汉字).
KANA_RATIO_JAPANESE = 0.10
#: 控制字符 (不含换行与制表) 占全部字符的比例超过此值视为二进制或乱码.
CONTROL_RATIO_BINARY = 0.02
#: 无 BOM 时判 UTF-16 的条件: 全是 ASCII 的内容里偶 / 奇数位置的 NUL 占该位置字节的比例至少为此值.
UTF16_NUL_RATIO = 0.3

_BOMS: tuple[tuple[bytes, str], ...] = (
    (codecs.BOM_UTF8, "utf-8-sig"),
    (codecs.BOM_UTF16_LE, "utf-16-le"),
    (codecs.BOM_UTF16_BE, "utf-16-be"),
)
#: 无 BOM、非 UTF-8 时的候选编码, 按拟合分取优 (见 ``_plausibility``).
_DOUBLE_BYTE_ENCODINGS = ("gb18030", "big5")
_COMMON_HAN = frozenset(
    "的一是不了人我在有他这這中大来來上国國个個到说說们們为為子和你地出道也时時年得就那要下以生会會自着著去之过過"
    "家学學对對可她里裡后後小么麼心多天而能好都然没沒日于於起还還发發成事只作当當想看文无無开開手十用主行方又如前所"
    "本见見经經头頭面公同三已老从從动動两兩长長知民样樣现現分将將外但身些与與高意进進把法此实實回二理美点點月明其种種"
    "声聲全工己话話儿兒者向情部正名定女问問力机機给給等几幾很业業最间間新什被第"
)
#: 两种编码的拟合分差不超过此值视为分不出高下.
_ENCODING_SCORE_MARGIN = 0.05
_SJIS = "cp932"

_ASS_NON_TEXT = re.compile(
    r"^(?:\[.*\]|Format:|Style:|Comment:|Title:|ScriptType:|WrapStyle:|PlayRes[XY]:|ScaledBorderAndShadow:|"
    r"Collisions:|Timer:|Synch Point:|Original|Script|Update|Last Style|Active Line|Video |Audio |"
    r"Aegisub|YCbCr|Colour|Colorspace)",
    re.IGNORECASE,
)
_TIMING = re.compile(r"\d{1,2}:\d{2}(?::\d{2})?[.,]\d{1,3}\s*-->")
_MICRODVD = re.compile(r"^(?:\{\d+\}){1,2}")
_OVERRIDE = re.compile(r"\{[^{}]*\}|<[^<>]*>")
_ESCAPES = re.compile(r"\\[Nnh]")
_VTT_BLOCK_HEADS = ("WEBVTT", "NOTE", "STYLE", "REGION")
_SRT_INDEX = re.compile(r"^\d+$")


class SubtitleVerdict(StrEnum):
    CHINESE = "chinese"
    JAPANESE = "japanese"
    #: 读得出, 但既不是中文也不是日文 (英文等), 或文字太少无从判定.
    OTHER = "other"
    #: 编码不在支持范围、乱码或二进制.
    UNREADABLE = "unreadable"


@dataclass(frozen=True, slots=True)
class SubtitleJudgement:
    """一份字幕的判定与依据, 供日志与以后核对."""

    verdict: SubtitleVerdict
    encoding: str | None = None
    han_ratio: float = 0.0
    kana_ratio: float = 0.0
    #: 中文特有字占汉字的比例 (``ZH_ONLY_CHARS``).
    zh_only_ratio: float = 0.0
    letters: int = 0
    #: 读不出或文字不足时的原因, 其余为空.
    reason: str = ""

    @property
    def is_chinese(self) -> bool:
        return self.verdict is SubtitleVerdict.CHINESE


def _decode_prefix(data: bytes, encoding: str, *, truncated: bool) -> str | None:
    """严格解码; 数据是被截断的前缀时容忍末尾半个字符. 解不出返回 None."""
    decoder = codecs.getincrementaldecoder(encoding)("strict")
    try:
        return decoder.decode(data, final=not truncated)
    except UnicodeDecodeError:
        return None


def _looks_utf16(data: bytes) -> str | None:
    """无 BOM 的 UTF-16: ASCII 字符的另一半字节是 NUL, 按奇偶位置的 NUL 比例判字节序."""
    sample = data[:4096]
    pairs = len(sample) // 2
    if pairs < 8:
        return None
    even_nul = sum(1 for i in range(0, pairs * 2, 2) if sample[i] == 0) / pairs
    odd_nul = sum(1 for i in range(1, pairs * 2, 2) if sample[i] == 0) / pairs
    if odd_nul >= UTF16_NUL_RATIO > even_nul:
        return "utf-16-le"
    if even_nul >= UTF16_NUL_RATIO > odd_nul:
        return "utf-16-be"
    return None


def _control_ratio(text: str) -> float:
    if not text:
        return 0.0
    bad = sum(1 for ch in text if ch not in "\r\n\t" and (unicodedata.category(ch) == "Cc" or ch == "�"))
    return bad / len(text)


def is_han(ch: str) -> bool:
    cp = ord(ch)
    return 0x4E00 <= cp <= 0x9FFF or 0x3400 <= cp <= 0x4DBF or 0xF900 <= cp <= 0xFAFF or 0x20000 <= cp <= 0x2FA1F


def is_kana(ch: str) -> bool:
    """平假名与片假名 (含假名扩展与长音符); 半角假名不算, 它是单字节编码解错的常见产物."""
    cp = ord(ch)
    return (0x3041 <= cp <= 0x30FF and cp not in (0x3099, 0x309A)) or 0x31F0 <= cp <= 0x31FF


def _japanese_legacy(data: bytes, *, truncated: bool) -> tuple[str, float] | None:
    """Shift-JIS 系 (cp932) 能严格解出且假名占比达标时, 返回 (文本, 假名比).

    GB18030 / Big5 常能把 Shift-JIS 的字节凑成汉字, 先看这一路才不会把日文误判成中文.
    """
    text = _decode_prefix(data, _SJIS, truncated=truncated)
    if text is None:
        return None
    letters = [ch for ch in _strip_markup(text) if unicodedata.category(ch).startswith("L")]
    if len(letters) < MIN_LETTER_COUNT:
        return None
    ratio = sum(1 for ch in letters if is_kana(ch)) / len(letters)
    return (text, ratio) if ratio >= KANA_RATIO_JAPANESE else None


def decode_subtitle_bytes(data: bytes, *, truncated: bool = False) -> tuple[str, str] | None:
    """按 BOM、无 BOM 的 UTF-16、UTF-8、GB18030、Big5 的顺序解码, 返回 (文本, 编码名); 都解不出为 None."""
    for bom, encoding in _BOMS:
        if data.startswith(bom):
            text = _decode_prefix(data[len(bom) :], encoding.removesuffix("-sig"), truncated=truncated)
            return None if text is None else (text, encoding)
    utf16 = _looks_utf16(data)
    if utf16 is not None:
        text = _decode_prefix(data, utf16, truncated=truncated)
        return None if text is None else (text, utf16)
    if b"\x00" in data:
        return None
    text = _decode_prefix(data, "utf-8", truncated=truncated)
    if text is not None:
        return text, "utf-8"
    tolerant = _decode_utf8_tolerant(data, truncated=truncated)
    if tolerant is not None:
        return tolerant, "utf-8"
    best: tuple[float, str, str] | None = None
    for encoding in _DOUBLE_BYTE_ENCODINGS:
        candidate = _decode_prefix(data, encoding, truncated=truncated)
        if candidate is None:
            continue
        score = _plausibility(candidate)
        # 严格大于才换: 分不出高下时保持优先级靠前的 GB18030.
        if best is None or score > best[0] + _ENCODING_SCORE_MARGIN:
            best = (score, candidate, encoding)
    if best is None:
        return None
    japanese = _japanese_legacy(data, truncated=truncated)
    if japanese is not None:
        return japanese[0], _SJIS
    return best[1], best[2]


def _decode_utf8_tolerant(data: bytes, *, truncated: bool) -> str | None:
    """UTF-8 有极少坏字节 (替换字符占比不超过 ``UTF8_BAD_RATIO_TOLERATED``) 时仍当 UTF-8 读."""
    decoder = codecs.getincrementaldecoder("utf-8")("replace")
    text = decoder.decode(data, final=not truncated)
    if not text or text.count("\ufffd") / len(text) > UTF8_BAD_RATIO_TOLERATED:
        return None
    return text


def _plausibility(text: str) -> float:
    """解出的汉字里有多少是最常用字 (简繁并列): 对的编码常用字占四成上下, 错的编码接近零.

    GB18030 与 Big5 的字节区间大半重叠, 两者常都能严格解出同一份字节, 只能靠内容分辨; 假名与别的字符不参与.
    """
    han = [ch for ch in text if is_han(ch)]
    if not han:
        return 0.0
    return sum(1 for ch in han if ch in _COMMON_HAN) / len(han)


def _strip_markup(text: str) -> str:
    """去掉时间轴、序号、样式与头部, 只留对白文字 (srt / vtt / ass / ssa / microdvd 通用)."""
    lines: list[str] = []
    for raw in text.lstrip("﻿").splitlines():
        line = raw.strip()
        if not line or _TIMING.search(line) or _SRT_INDEX.match(line) or line.startswith(_VTT_BLOCK_HEADS):
            continue
        if line.lower().startswith("dialogue:"):
            line = line.split(",", 9)[-1]
        elif _ASS_NON_TEXT.match(line):
            continue
        line = _MICRODVD.sub("", line)
        line = _ESCAPES.sub(" ", _OVERRIDE.sub("", line))
        lines.append(line)
    return "\n".join(lines)


@dataclass(frozen=True, slots=True)
class TextStats:
    verdict: SubtitleVerdict
    han_ratio: float
    kana_ratio: float
    zh_only_ratio: float
    letters: int


def judge_subtitle_text(text: str) -> TextStats:
    """文本层判定; 汉字比与假名比以文字 (字母类字符) 总数为分母, 特有字比以汉字数为分母.

    顺序: 汉字够多且有特有字 → 中文 (中日双语字幕的假名比高, 不能先看假名);
    文字太少 → 其它; 假名比高 → 日文; 汉字比够且有特有字 → 中文 (已被第一条覆盖, 只在汉字少于下限时到达);
    其余 (含汉字很多但没有一个特有字的日文) → 其它.
    """
    letters = [ch for ch in _strip_markup(text) if unicodedata.category(ch).startswith("L")]
    total = len(letters)
    han_count = sum(1 for ch in letters if is_han(ch))
    kana_count = sum(1 for ch in letters if is_kana(ch))
    zh_only_chars = [ch for ch in letters if ch in ZH_ONLY_CHARS]
    zh_only_count = len(zh_only_chars)
    zh_only_kinds = len(set(zh_only_chars))
    han = han_count / total if total else 0.0
    kana = kana_count / total if total else 0.0
    zh_only = zh_only_count / han_count if han_count else 0.0

    def stats(verdict: SubtitleVerdict) -> TextStats:
        return TextStats(verdict, han, kana, zh_only, total)

    if (
        total >= MIN_LETTERS_FOR_ZH_ONLY
        and han_count >= MIN_HAN_FOR_ZH_ONLY
        and zh_only_kinds >= MIN_ZH_ONLY_DISTINCT
        and zh_only >= ZH_ONLY_RATIO_CHINESE
    ):
        return stats(SubtitleVerdict.CHINESE)
    if total < MIN_LETTER_COUNT:
        return stats(SubtitleVerdict.OTHER)
    if kana >= KANA_RATIO_JAPANESE:
        return stats(SubtitleVerdict.JAPANESE)
    if han >= HAN_RATIO_CHINESE and zh_only_kinds >= MIN_ZH_ONLY_DISTINCT:
        return stats(SubtitleVerdict.CHINESE)
    return stats(SubtitleVerdict.OTHER)


def judge_subtitle_bytes(data: bytes, *, truncated: bool = False) -> SubtitleJudgement:
    """字节层判定: 解码、去标记、统计汉字与假名. 不抛异常."""
    if not data:
        return SubtitleJudgement(SubtitleVerdict.UNREADABLE, reason="空文件")
    decoded = decode_subtitle_bytes(data, truncated=truncated)
    if decoded is None:
        return SubtitleJudgement(SubtitleVerdict.UNREADABLE, reason="不是 UTF-8 / UTF-16 / GB18030 / Big5 文本")
    text, encoding = decoded
    if _control_ratio(text) > CONTROL_RATIO_BINARY:
        return SubtitleJudgement(
            SubtitleVerdict.UNREADABLE, encoding=encoding, reason="含大量控制字符, 疑为二进制或乱码"
        )
    stats = judge_subtitle_text(text)
    reason = (
        f"文字只有 {stats.letters} 个, 不足 {MIN_LETTER_COUNT}"
        if stats.letters < MIN_LETTER_COUNT and stats.verdict is not SubtitleVerdict.CHINESE
        else ""
    )
    return SubtitleJudgement(
        stats.verdict,
        encoding=encoding,
        han_ratio=stats.han_ratio,
        kana_ratio=stats.kana_ratio,
        zh_only_ratio=stats.zh_only_ratio,
        letters=stats.letters,
        reason=reason,
    )
