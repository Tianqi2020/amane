"""外挂字幕的语言判定: 只读字幕正文的前若干 KB, 判成中文、日文、其它或读不出.

中字标签的唯一依据 (文件名里的「中字」「-C」不算): 存在关联的外挂字幕, 且正文判为中文.
本模块只做字节 / 文本层的纯计算, 磁盘读取与关联字幕的发现在 `library/subtitle_judgement.py`.
改任何规则或阈值时 ``SUBTITLE_RULE_VERSION`` 手动加一: 判定记录按它决定是否沿用;
``subtitle_rule_fingerprint`` 把阈值与特有字集算成哈希, 测试把它与规则版本绑在一起, 改了判据忘记加一会失败.

中文的判据分两层 (都满足才判中文):
1. 是不是中文 (字符层): 中文特有字 (``ZH_ONLY_CHARS``) 至少 ``MIN_ZH_ONLY_DISTINCT`` 种, 并且汉字够多时特有字占汉字
   不低于 ``ZH_ONLY_RATIO_CHINESE``、汉字不够多时汉字占文字不低于 ``HAN_RATIO_CHINESE``.
2. 中文是不是对白的主体 (行层): 「中文行」(含汉字且不含假名, 或含特有字) 占含汉字 / 假名的对白行的比例
   不低于 ``ZH_LINE_SHARE_CHINESE``. 只看字符层时, 日文字幕里夹两行中文歌词或招牌也能凑够特有字, 被误判为中文;
   中日双语字幕里中文行约占一半, 日文字幕夹几行中文远到不了门槛.
"""

from __future__ import annotations

import codecs
import hashlib
import re
import unicodedata
from dataclasses import dataclass
from enum import StrEnum

#: 判定规则版本: 改规则或阈值时手动加一, 库里已有的判定记录随之作废重判.
SUBTITLE_RULE_VERSION = (
    6  # 6: (12-21 审计 O2) 中文特有字表用简繁 / 日文编码表对照扩充, 加「几乎没有假名的纯汉字字幕判中文」
)
#: 读字幕正文的字节上限; 文件更大时只取开头, 末尾被截断的多字节字符按未完成处理.
SUBTITLE_READ_LIMIT_BYTES = 64 * 1024
#: 去掉标记后的文字 (字母类字符) 少于此数无从判定, 记为「其它」.
MIN_LETTER_COUNT = 20
#: 汉字数少于 ``MIN_HAN_FOR_ZH_ONLY`` 时, 汉字占文字的比例达到此值才算有中文 (同时必须有中文特有字).
HAN_RATIO_CHINESE = 0.20
#: 只在中文里用 (简体常用字, 以及日文不用的繁体字) 的字. 日文汉字与中文共用的字不放进来.
#: 原先手写的 29 字 (``_LEGACY_ZH_ONLY``) 加上按编码表对照生成的 (``_generate_zh_only``).
_LEGACY_ZH_ONLY = "们們这這吗嗎呢吧么麼沒个你她哪怎咱啥给还让讓说說"


def _generate_zh_only() -> frozenset[str]:
    """(12-21 审计 O2) 简体中文字符集 GB2312 与繁体 Big5 的汉字里, 日文编码 (cp932, 含 JIS X 0208 全部与 NEC / IBM 扩充) 编不出来的字:
    简体专用字形 (``们这吗`` 一类) 与日文不用的繁体字. 日文汉字与中文共用的字 (``個給没還``) 日文编码里有, 自然不在其中. 只依赖标准库编码表, 没有手写长串."""

    def japanese(ch: str) -> bool:
        try:
            ch.encode("cp932")
        except UnicodeEncodeError:
            return False
        return True

    found: set[str] = set()
    for lead in range(0xB0, 0xF8):  # GB2312 一二级汉字区
        for trail in range(0xA1, 0xFF):
            try:
                ch = bytes((lead, trail)).decode("gb2312")
            except UnicodeDecodeError:
                continue
            if not japanese(ch):
                found.add(ch)
    for lead in range(0xA4, 0xFA):  # Big5 常用字与次常用字
        for trail in (*range(0x40, 0x7F), *range(0xA1, 0xFF)):
            try:
                ch = bytes((lead, trail)).decode("big5")
            except UnicodeDecodeError:
                continue
            if is_han(ch) and not japanese(ch):
                found.add(ch)
    return frozenset(found)


#: 汉字数不少于此值时看特有字占汉字的比例, 少于此值时看汉字占文字的比例.
MIN_HAN_FOR_ZH_ONLY = 20
#: 至少命中几种不同的特有字才算信号 (日文里偶尔出现的单个字重复多次不够).
MIN_ZH_ONLY_DISTINCT = 2
#: 特有字占汉字的比例达到此值才算有中文 (字符层; 中日双语字幕里假名比会很高, 因此不先看假名比).
ZH_ONLY_RATIO_CHINESE = 0.02
#: 中文行占含汉字 / 假名的对白行的比例达到此值, 才算中文是对白主体 (行层).
#: 开发库 763 份真实中文字幕最低 0.997; 中日双语 (一句中文一句日文) 约 0.5; 几百字日文夹两行中文歌词约 0.06~0.14.
ZH_LINE_SHARE_CHINESE = 0.30
#: UTF-8 解码出替换字符的比例不超过此值时容错, 仍按 UTF-8 (少量坏字节不该让整份回落到别的编码).
UTF8_BAD_RATIO_TOLERATED = 0.001
#: 其它编码都解不出时的最后一道「部分损坏的 UTF-8」(例: 多字节字的尾字节被换成 ``?`` 的转码事故, 剩下的仍是能看的中文).
#: 两条都满足才收: 替换字符占非 ASCII 字符不超过 ``UTF8_DAMAGED_BAD_SHARE_MAX`` (分母不用全文, 免得 ASCII 多的
#: GBK / Big5 特效 ASS、cp1252 西文字幕被稀释后混进来; 实测 PRED-464.chs.srt 0.29, 误解码 0.79~1.00),
#: 且其余非 ASCII 字符里汉字或假名至少占 ``UTF8_DAMAGED_CJK_SHARE_MIN`` (PRED-464 0.93, 误解码 0.00~0.08).
UTF8_DAMAGED_BAD_SHARE_MAX = 0.5
UTF8_DAMAGED_CJK_SHARE_MIN = 0.8
#: 末尾成片的 NUL (下载未完成、预分配空间) 先去掉; 其余零星 NUL 不超过全部字节的此比例时剔除后再判,
#: 更多视为二进制. UTF-16 先于此判.
STRAY_NUL_RATIO_TOLERATED = 0.001
#: 假名占文字的比例达到此值判为日文, 优先于汉字比例 (日文也有大量汉字).
KANA_RATIO_JAPANESE = 0.10
#: (12-21 审计 O2) 几乎没有假名的纯汉字字幕: 日文字幕必有假名, 假名比低于此值且汉字比不低于 ``PURE_HAN_RATIO``、文字不少于
#: ``PURE_HAN_MIN_LETTERS`` 时直接认作中文字符层 (不要求特有字; 文件名里的「中字」仍不作依据).
PURE_HAN_KANA_MAX = 0.01
PURE_HAN_RATIO = 0.90
PURE_HAN_MIN_LETTERS = 40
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
#: 部分损坏的 UTF-8 的编码名 (记进判定记录, 与正常 ``utf-8`` 区分).
UTF8_DAMAGED = "utf-8-damaged"

_ASS_NON_TEXT = re.compile(
    r"^(?:\[.*\]|Format:|Style:|Comment:|Title:|ScriptType:|WrapStyle:|PlayRes[XY]:|ScaledBorderAndShadow:|"
    r"Collisions:|Timer:|Synch Point:|Original|Script|Update|Last Style|Active Line|Video |Audio |"
    r"Aegisub|YCbCr|Colour|Colorspace)",
    re.IGNORECASE,
)
_TIMING = re.compile(r"\d{1,2}:\d{2}(?::\d{2})?[.,]\d{1,3}\s*-->")
_MICRODVD = re.compile(r"^(?:\{\d+\}){1,2}")
_OVERRIDE = re.compile(r"\{[^{}]*\}|<[^<>]*>")
#: ASS 的 ``\N`` / ``\n`` 是换行 (中日双语常把两种语言放进同一条的两行), ``\h`` 是空格.
_LINE_BREAKS = re.compile(r"\\[Nn]")
_HARD_SPACE = re.compile(r"\\h")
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
    #: 中文行占含汉字 / 假名的对白行的比例 (见模块说明的行层判据).
    zh_line_share: float = 0.0
    letters: int = 0
    #: 读不出或文字不足时的原因; 部分损坏的 UTF-8 记损坏比例; 其余为空.
    reason: str = ""
    #: 读文件时出了 ``OSError`` (网络盘抖动等偶发失败); 空文件 / 编码不支持 / 二进制是确定的结论, 不置位.
    read_error: bool = False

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


ZH_ONLY_CHARS = _generate_zh_only() | frozenset(_LEGACY_ZH_ONLY)


def _japanese_legacy(data: bytes, *, truncated: bool) -> tuple[str, float] | None:
    """Shift-JIS 系 (cp932) 能严格解出且假名占比达标时, 返回 (文本, 假名比).

    GB18030 / Big5 常能把 Shift-JIS 的字节凑成汉字, 先看这一路才不会把日文误判成中文.
    """
    text = _decode_prefix(data, _SJIS, truncated=truncated)
    if text is None:
        return None
    letters = [ch for ch in _strip_markup(text) if _is_letter(ch)]
    if len(letters) < MIN_LETTER_COUNT:
        return None
    ratio = sum(1 for ch in letters if is_kana(ch)) / len(letters)
    return (text, ratio) if ratio >= KANA_RATIO_JAPANESE else None


def decode_subtitle_bytes(data: bytes, *, truncated: bool = False) -> tuple[str, str] | None:
    """按 BOM、无 BOM 的 UTF-16、UTF-8、GB18030 / Big5 (假名够多的 Shift-JIS 优先)、cp932 的顺序解码.

    返回 (文本, 编码名); 都解不出为 None.
    """
    for bom, encoding in _BOMS:
        if data.startswith(bom):
            text = _decode_prefix(data[len(bom) :], encoding.removesuffix("-sig"), truncated=truncated)
            return None if text is None else (text, encoding)
    utf16 = _looks_utf16(data)
    if utf16 is not None:
        text = _decode_prefix(data, utf16, truncated=truncated)
        return None if text is None else (text, utf16)
    data = data.rstrip(b"\x00")
    if nul := data.count(0):
        # 零星 NUL 剔除后照常判; 夹在正文里成片的 NUL 不是文本.
        if nul > max(1, int(len(data) * STRAY_NUL_RATIO_TOLERATED)):
            return None
        data = data.replace(b"\x00", b"")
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
    japanese = _japanese_legacy(data, truncated=truncated)
    if japanese is not None:
        return japanese[0], _SJIS
    if best is not None:
        return best[1], best[2]
    # GB18030 与 Big5 都解不开: 半角片假名 (0xA1~0xDF 单字节) 等只有 Shift-JIS 认的字节, 按 cp932 再试一次.
    text = _decode_prefix(data, _SJIS, truncated=truncated)
    if text is not None:
        return text, _SJIS
    damaged = _decode_utf8_damaged(data, truncated=truncated)
    return None if damaged is None else (damaged, UTF8_DAMAGED)


def _decode_utf8_damaged(data: bytes, *, truncated: bool) -> str | None:
    """「部分损坏的 UTF-8」: 坏字节只占非 ASCII 的小部分, 且其余非 ASCII 大多是汉字或假名 (见 ``UTF8_DAMAGED_*``)."""
    decoder = codecs.getincrementaldecoder("utf-8")("replace")
    text = decoder.decode(data, final=not truncated)
    non_ascii = [ch for ch in text if ord(ch) > 0x7F]
    bad = sum(1 for ch in non_ascii if ch == "\ufffd")
    rest = len(non_ascii) - bad
    if not bad or not rest or bad / len(non_ascii) > UTF8_DAMAGED_BAD_SHARE_MAX:
        return None
    cjk = sum(1 for ch in non_ascii if ch != "\ufffd" and (is_han(ch) or is_kana(ch)))
    return text if cjk / rest >= UTF8_DAMAGED_CJK_SHARE_MIN else None


def _decode_utf8_tolerant(data: bytes, *, truncated: bool) -> str | None:
    """UTF-8 坏字节不多 (替换字符占比不超过 ``UTF8_BAD_RATIO_TOLERATED``) 时仍当 UTF-8 读."""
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
        line = _HARD_SPACE.sub(" ", _LINE_BREAKS.sub("\n", _OVERRIDE.sub("", line)))
        lines.append(line)
    return "\n".join(lines)


@dataclass(frozen=True, slots=True)
class TextStats:
    verdict: SubtitleVerdict
    han_ratio: float
    kana_ratio: float
    zh_only_ratio: float
    zh_line_share: float
    letters: int


def _is_letter(ch: str) -> bool:
    return unicodedata.category(ch).startswith("L")


def _zh_line_share(dialogue: str) -> float:
    """行层: 中文行数 / 含汉字或假名的对白行数. 只有英文等的行不参与.

    中文行 = 含汉字且不含假名, 或含中文特有字 (中文对白里夹「あっ」之类的拟声假名仍算中文行).
    按行数而不按字数: 中文比日文紧凑, 同一句的中文行字数常只有日文行的一半多, 按字数算中日双语会被压低;
    按行数算中日双语恒在一半上下.
    """
    cjk_lines = zh_lines = 0
    for line in dialogue.splitlines():
        has_han = any(is_han(ch) for ch in line)
        has_kana = any(is_kana(ch) for ch in line)
        if not has_han and not has_kana:
            continue
        cjk_lines += 1
        if has_han and (not has_kana or any(ch in ZH_ONLY_CHARS for ch in line)):
            zh_lines += 1
    return zh_lines / cjk_lines if cjk_lines else 0.0


def judge_subtitle_text(text: str) -> TextStats:
    """文本层判定; 汉字比与假名比以文字 (字母类字符) 总数为分母, 特有字比以汉字数为分母.

    顺序: 文字太少 → 其它; 字符层有中文且行层中文是主体 → 中文 (中日双语的假名比高, 不能先看假名);
    假名比高 → 日文; 其余 (汉字很多但没有特有字的日文、只夹几行中文的英文等) → 其它.
    """
    dialogue = _strip_markup(text)
    letters = [ch for ch in dialogue if _is_letter(ch)]
    total = len(letters)
    han_count = sum(1 for ch in letters if is_han(ch))
    kana_count = sum(1 for ch in letters if is_kana(ch))
    zh_only_chars = [ch for ch in letters if ch in ZH_ONLY_CHARS]
    zh_only_kinds = len(set(zh_only_chars))
    han = han_count / total if total else 0.0
    kana = kana_count / total if total else 0.0
    zh_only = len(zh_only_chars) / han_count if han_count else 0.0
    line_share = _zh_line_share(dialogue)

    def stats(verdict: SubtitleVerdict) -> TextStats:
        return TextStats(verdict, han, kana, zh_only, line_share, total)

    if total < MIN_LETTER_COUNT:
        return stats(SubtitleVerdict.OTHER)
    has_chinese = zh_only_kinds >= MIN_ZH_ONLY_DISTINCT and (
        zh_only >= ZH_ONLY_RATIO_CHINESE if han_count >= MIN_HAN_FOR_ZH_ONLY else han >= HAN_RATIO_CHINESE
    )
    pure_han = kana < PURE_HAN_KANA_MAX and han >= PURE_HAN_RATIO and total >= PURE_HAN_MIN_LETTERS
    if (has_chinese or pure_han) and line_share >= ZH_LINE_SHARE_CHINESE:
        return stats(SubtitleVerdict.CHINESE)
    if kana >= KANA_RATIO_JAPANESE:
        return stats(SubtitleVerdict.JAPANESE)
    return stats(SubtitleVerdict.OTHER)


def subtitle_rule_fingerprint() -> str:
    """判据的指纹: 各阈值、编码顺序与字集的 SHA-256 前 16 位. 测试把它与 ``SUBTITLE_RULE_VERSION`` 绑定."""
    parts = [
        f"MIN_LETTER_COUNT={MIN_LETTER_COUNT}",
        f"HAN_RATIO_CHINESE={HAN_RATIO_CHINESE}",
        f"ZH_ONLY_CHARS=gb2312+big5-minus-cp932+{_LEGACY_ZH_ONLY}",  # 生成规则, 不哈希生成结果 (各 Python 版本的编码表可能有细微出入)
        f"PURE_HAN={PURE_HAN_KANA_MAX},{PURE_HAN_RATIO},{PURE_HAN_MIN_LETTERS}",
        f"MIN_HAN_FOR_ZH_ONLY={MIN_HAN_FOR_ZH_ONLY}",
        f"MIN_ZH_ONLY_DISTINCT={MIN_ZH_ONLY_DISTINCT}",
        f"ZH_ONLY_RATIO_CHINESE={ZH_ONLY_RATIO_CHINESE}",
        f"ZH_LINE_SHARE_CHINESE={ZH_LINE_SHARE_CHINESE}",
        f"KANA_RATIO_JAPANESE={KANA_RATIO_JAPANESE}",
        f"UTF8_BAD_RATIO_TOLERATED={UTF8_BAD_RATIO_TOLERATED}",
        f"UTF8_DAMAGED_BAD_SHARE_MAX={UTF8_DAMAGED_BAD_SHARE_MAX}",
        f"UTF8_DAMAGED_CJK_SHARE_MIN={UTF8_DAMAGED_CJK_SHARE_MIN}",
        "STRIP_TRAILING_NUL=1",
        f"STRAY_NUL_RATIO_TOLERATED={STRAY_NUL_RATIO_TOLERATED}",
        f"CONTROL_RATIO_BINARY={CONTROL_RATIO_BINARY}",
        f"UTF16_NUL_RATIO={UTF16_NUL_RATIO}",
        f"SUBTITLE_READ_LIMIT_BYTES={SUBTITLE_READ_LIMIT_BYTES}",
        f"ENCODINGS={','.join(_DOUBLE_BYTE_ENCODINGS)},{_SJIS}",
        f"ENCODING_SCORE_MARGIN={_ENCODING_SCORE_MARGIN}",
        f"COMMON_HAN={''.join(sorted(_COMMON_HAN))}",
    ]
    return hashlib.sha256("\n".join(parts).encode("utf-8")).hexdigest()[:16]


def judge_subtitle_bytes(data: bytes, *, truncated: bool = False) -> SubtitleJudgement:
    """字节层判定: 解码、去标记、统计汉字与假名. 不抛异常."""
    if not data:
        return SubtitleJudgement(SubtitleVerdict.UNREADABLE, reason="空文件")
    decoded = decode_subtitle_bytes(data, truncated=truncated)
    if decoded is None:
        return SubtitleJudgement(
            SubtitleVerdict.UNREADABLE, reason="不是 UTF-8 / UTF-16 / GB18030 / Big5 / Shift-JIS 文本"
        )
    text, encoding = decoded
    note = ""
    if encoding == UTF8_DAMAGED:
        non_ascii = sum(1 for ch in text if ord(ch) > 0x7F)
        bad = text.count("\ufffd") / non_ascii
        note = f"UTF-8 部分损坏 (非 ASCII 字符中 {bad:.1%} 是坏字节), 按其余内容判定"
        text = text.replace("\ufffd", "")
    if _control_ratio(text) > CONTROL_RATIO_BINARY:
        return SubtitleJudgement(
            SubtitleVerdict.UNREADABLE, encoding=encoding, reason="含大量控制字符, 疑为二进制或乱码"
        )
    stats = judge_subtitle_text(text)
    reason = f"文字只有 {stats.letters} 个, 不足 {MIN_LETTER_COUNT}" if stats.letters < MIN_LETTER_COUNT else note
    return SubtitleJudgement(
        stats.verdict,
        encoding=encoding,
        han_ratio=stats.han_ratio,
        kana_ratio=stats.kana_ratio,
        zh_only_ratio=stats.zh_only_ratio,
        zh_line_share=stats.zh_line_share,
        letters=stats.letters,
        reason=reason,
    )
