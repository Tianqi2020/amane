"""外挂字幕的语言判定: 只读字幕正文的前若干 KB, 判成中文、日文、其它或读不出.

中字标签的唯一依据 (文件名里的「中字」「-C」不算): 存在关联的外挂字幕, 且正文判为中文.
本模块只做字节 / 文本层的纯计算, 磁盘读取与关联字幕的发现在 `library/rules.py`.
"""

from __future__ import annotations

import codecs
import re
import unicodedata
from dataclasses import dataclass
from enum import StrEnum

#: 读字幕正文的字节上限; 文件更大时只取开头, 末尾被截断的多字节字符按未完成处理.
SUBTITLE_READ_LIMIT_BYTES = 64 * 1024
#: 去掉标记后的文字 (字母类字符) 少于此数无从判定, 记为「其它」.
MIN_LETTER_COUNT = 20
#: 汉字占文字的比例达到此值判为中文 (含双语字幕里汉字比英文字母少的情形).
HAN_RATIO_CHINESE = 0.20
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
_COMMON_LEAD = {"gb18030": (0xB0, 0xD7), "big5": (0xA4, 0xC5)}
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
    best: tuple[float, str, str] | None = None
    for encoding in _DOUBLE_BYTE_ENCODINGS:
        candidate = _decode_prefix(data, encoding, truncated=truncated)
        if candidate is None:
            continue
        score = _plausibility(candidate, encoding)
        # 严格大于才换: 分不出高下时保持优先级靠前的 GB18030.
        if best is None or score > best[0] + _ENCODING_SCORE_MARGIN:
            best = (score, candidate, encoding)
    if best is None:
        return None
    japanese = _japanese_legacy(data, truncated=truncated)
    if japanese is not None:
        return japanese[0], _SJIS
    return best[1], best[2]


def _plausibility(text: str, encoding: str) -> float:
    """按该编码解出的文字有多像正常文本: 汉字落在该编码的常用字区、其它字符是 ASCII / 常见标点的比例.

    GB18030 与 Big5 的字节区间大半重叠, 两者常都能严格解出同一份字节; 错的那个会解出假名、希腊字母、
    生僻字. 常用字区: GB2312 一级 (首字节 B0-D7) 与 Big5 常用字 (首字节 A4-C5).
    """
    if not text:
        return 0.0
    low, high = _COMMON_LEAD[encoding]
    good = 0
    for ch in text:
        if ch.isascii() or ch in "\u3000\u3001\u3002\uff0c\uff1a\uff1b\uff01\uff1f\u2026\u300c\u300d":
            good += 1
        elif is_han(ch):
            try:
                lead = ch.encode(encoding)[0]
            except UnicodeEncodeError:
                continue
            good += low <= lead <= high
    return good / len(text)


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


def judge_subtitle_text(text: str) -> tuple[SubtitleVerdict, float, float, int]:
    """文本层判定, 返回 (结论, 汉字比, 假名比, 文字数); 比例以文字 (字母类字符) 总数为分母."""
    letters = [ch for ch in _strip_markup(text) if unicodedata.category(ch).startswith("L")]
    total = len(letters)
    if total < MIN_LETTER_COUNT:
        return SubtitleVerdict.OTHER, 0.0, 0.0, total
    han = sum(1 for ch in letters if is_han(ch)) / total
    kana = sum(1 for ch in letters if is_kana(ch)) / total
    if kana >= KANA_RATIO_JAPANESE:
        return SubtitleVerdict.JAPANESE, han, kana, total
    if han >= HAN_RATIO_CHINESE:
        return SubtitleVerdict.CHINESE, han, kana, total
    return SubtitleVerdict.OTHER, han, kana, total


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
    verdict, han, kana, letters = judge_subtitle_text(text)
    reason = f"文字只有 {letters} 个, 不足 {MIN_LETTER_COUNT}" if letters < MIN_LETTER_COUNT else ""
    return SubtitleJudgement(verdict, encoding=encoding, han_ratio=han, kana_ratio=kana, letters=letters, reason=reason)
