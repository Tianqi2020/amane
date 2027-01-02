"""(fork) 译后检查: 译文和原文对不对得上. 影片简介、演员简介、一句话介绍同一套, 接在 ``translator.invalid_translation_reason`` 之后.

分两档:

- **必须重译** (``blocking``): 不采用这份译文. 占位符残片、网页代码与实体、拼坏的日期、原文没有的日期 / 年份 / 年龄 / 两位以上的数字、漏掉成片句子、整句没译.
- **可以先用、但要再试**: 原文的年份 / 年龄 / 数字在译文里没了、要保留的名字丢了或被改写、夹着没译的普通假名词. 先采用, 排队再试, 取毛病最少的一次.

只看文字本身, 不带具体作品的词表. 纯函数, 不依赖数据库. 原文与译文相同 (中文来源不经模型) 时只有残留与整句没译两类能命中.
"""

from __future__ import annotations

import re
import unicodedata
from collections.abc import Iterable
from dataclasses import dataclass

from ..aggregate import tunables
from ..enums import Language
from ..utils import zhconv
from ..utils.glyphs import SHINJITAI_FOLD
from ..utils.language import is_chinese_target
from .term_guard import HONORIFICS, compiled_term, squash, term_pattern
from .term_keep import is_common_katakana, is_genre_word

__all__ = [
    "CHECK_PREFIX",
    "Issue",
    "blocking_reason",
    "check_translation",
    "issue_summary",
    "japanese_sentences",
    "named_readings",
    "opening_readings",
    "restore_reading",
    "rewritten_names",
    "severity",
]

CHECK_PREFIX = "quality:"
"""译文记录 ``error_kind`` 里记毛病时的前缀: ``quality:name_lost,year_lost``."""


@dataclass(frozen=True, slots=True)
class Issue:
    code: str
    blocking: bool
    detail: str = ""


def blocking_reason(issues: Iterable[Issue]) -> str | None:
    return next((i.code for i in issues if i.blocking), None)


def severity(issues: Iterable[Issue]) -> tuple[int, int]:
    """比两份译文用: (必须重译的毛病数, 其余毛病数), 小的好."""
    found = list(issues)
    return sum(i.blocking for i in found), sum(not i.blocking for i in found)


def issue_summary(issues: Iterable[Issue]) -> str | None:
    """写进记录的原因; 没有毛病为 ``None``."""
    codes = dict.fromkeys(i.code for i in issues)
    return CHECK_PREFIX + ",".join(codes) if codes else None


# ---------- 残留 ----------

_HOLDER = re.compile(r"⟦\s*T\d+\s*⟧")
_ENTITY = re.compile(r"&(?:#\d{2,7}|#x[0-9a-fA-F]{2,6}|amp|lt|gt|quot|apos|nbsp|hearts|middot|hellip|mdash|ndash);")
_MARKUP = re.compile(
    r"mw-parser-output|</?(?:br|p|div|span|ref|sup|sub|a|style|script|think)\b[^<>]{0,80}>|"
    r"[.#@][A-Za-z][\w-]*[^{}\n]{0,120}\{\s*[a-z-]+\s*:[^{}]*\}"
)


def _leftovers(translated: str, source: str) -> list[Issue]:
    found: list[Issue] = []
    rest = _HOLDER.sub(lambda m: "" if m[0] in source else m[0], translated)
    if ("⟦" in rest and "⟦" not in source) or ("⟧" in rest and "⟧" not in source) or _HOLDER.search(rest):
        found.append(Issue("placeholder", True))
    if (match := _ENTITY.search(translated)) and match[0] not in source:
        found.append(Issue("html_entity", True, match[0]))
    if match := _MARKUP.search(translated):
        found.append(Issue("markup", True, match[0][:40]))
    return found


# ---------- 数字 ----------

_DIGITS = {c: i for i, c in enumerate("零一二三四五六七八九")} | {"〇": 0, "两": 2, "兩": 2, "元": 1}
_CN_BEFORE_UNIT = re.compile(r"[零〇一二两兩三四五六七八九十百元]+(?=\s*(?:年|月|日|歳|才|岁|歲|周岁|周年))")
_ERAS = {"昭和": 1925, "平成": 1988, "令和": 2018, "大正": 1911}
_ERA = re.compile(rf"({'|'.join(_ERAS)})\s*(\d{{1,2}}|元)\s*年?")
_MONTH_NAMES = [
    "january",
    "february",
    "march",
    "april",
    "may",
    "june",
    "july",
    "august",
    "september",
    "october",
    "november",
    "december",
]
_EN_DATE = re.compile(
    rf"\b({'|'.join(_MONTH_NAMES)}|jan|feb|mar|apr|jun|jul|aug|sept?|oct|nov|dec)\.?\s+(\d{{1,2}})(?!\d)", re.IGNORECASE
)
_EN_DATE_REVERSED = re.compile(rf"(?<!\d)(\d{{1,2}})(?:st|nd|rd|th)?\s+({'|'.join(_MONTH_NAMES)})\b", re.IGNORECASE)
_EN_WORDS = dict(
    zip(
        [
            "one",
            "two",
            "three",
            "four",
            "five",
            "six",
            "seven",
            "eight",
            "nine",
            "ten",
            "eleven",
            "twelve",
            "thirteen",
            "fourteen",
            "fifteen",
            "sixteen",
            "seventeen",
            "eighteen",
            "nineteen",
            "twenty",
            "thirty",
            "forty",
            "fifty",
            "sixty",
        ],
        [*range(1, 21), 30, 40, 50, 60],
        strict=True,
    )
)
_WORD_VALUES = (
    (re.compile("ハタチ|はたち|成人式"), 20),
    (re.compile("アラサー|三十路|みそじ"), 30),
    (re.compile("アラフォー|四十路|よそじ"), 40),
    (re.compile("アラフィフ|五十路|いそじ"), 50),
    (re.compile("還暦|六十路"), 60),
)
_NUMERIC_DATE = re.compile(r"(?<!\d)((?:19|20)\d\d)\s*[-/.]\s*(\d{1,2})\s*[-/.]\s*(\d{1,2})(?!\d)")
_MONTH_DAY = re.compile(r"(?<!\d)(\d{1,2})\s*月\s*(\d{1,2})\s*[日号]")
_SLASH_DAY = re.compile(r"(?<![\d/])(\d{1,2})/(\d{1,2})(?![\d/])")
_BARE_DAY = re.compile(r"(?<![\d月])(\d{1,2})\s*日(?![間间本])")
# 「8月17週」(那一周) 与「5月7・14日」
_WEEK_DAY = re.compile(r"(?<!\d)(\d{1,2})\s*月\s*(\d{1,2})\s*[週周]")
# (fork) 原文笔误「8月3月」= 8月3日 (月份不接在「N个月」的意思上)
_MISTYPED_DAY = re.compile(r"(?<!\d)(\d{1,2})\s*月\s*(\d{1,2})\s*月(?![以间間份])")
_LISTED_DAYS = re.compile(r"(?<!\d)(\d{1,2})\s*月\s*(\d{1,2})\s*[・、,~〜～-]\s*(\d{1,2})\s*日")
_HALF_DECADE = re.compile(r"(\d0)\s*代(前半|半ば|中頃|後半)")
_WRITTEN_YEAR = re.compile(r"(?<!\d)((?:19|20)\d\d)\s*年(?!代)")
_AGE = re.compile(r"(?<![\d.])(\d{1,2})\s*(?:周岁|周歲|岁|歲|歳|才(?![能华華貌艺藝气氣女子]))")
_EN_AGE = re.compile(r"(?<!\d)(\d{1,2})[- ]years?[- ]old|\baged?\s+(\d{1,2})(?!\d)", re.IGNORECASE)
_BAD_DATE = re.compile(
    r"(?<![\d.\-])\d-\d{2,3}\s*年|\d形似\d{2,4}\s*年|(?<![\d.\-])\d-\d\s*年\s*\d{1,2}\s*月|\d形\d{1,3}\s*年|(?<![\d.\-])\d形(?=⟦)"
)


_MIN_AGE = 10
"""比这小的「N岁」多是年龄差 (大一岁), 不查."""


def _cn_value(text: str) -> int:
    if not any(c in "十百" for c in text):
        return int("".join(str(_DIGITS[c]) for c in text))
    total = digit = 0
    for char in text:
        if char in _DIGITS:
            digit = _DIGITS[char]
        else:
            total += (digit or 1) * (10 if char == "十" else 100)
            digit = 0
    return total + digit


def _normalize(text: str) -> str:
    """全角归一、汉字数字 (后面跟年月日岁的) 换阿拉伯数字, 去掉占位符与千位分隔."""
    text = unicodedata.normalize("NFKC", _HOLDER.sub(" ", text))
    text = re.sub(r"(?<=\d),(?=\d{3}(?!\d))", "", text)
    return _CN_BEFORE_UNIT.sub(lambda m: m[0] if m[0] == "元" else str(_cn_value(m[0])), text)


def _numbers(text: str) -> set[int]:
    """原文 / 译文里出现过的全部整数 (含年号换算、数词与年龄俗称): 判「原文有没有」时从宽."""
    out = {int(n) for n in re.findall(r"\d+", text)}
    for era, number in _ERA.findall(text):
        year = 1 if number == "元" else int(number)
        out |= {year, _ERAS[era] + year}
    out |= {_cn_value(run) for run in re.findall("[一二三四五六七八九]?[十百][一二三四五六七八九十]*", text)}
    if re.search("(?:ひと|一)回り", text):
        out |= {10, 12}
    lowered = text.lower()
    out |= {value for word, value in _EN_WORDS.items() if re.search(rf"\b{word}\b", lowered)}
    out |= {value for pattern, value in _WORD_VALUES if pattern.search(text)}
    for decade, part in _HALF_DECADE.findall(text):
        out.add(int(decade) + {"前半": 2, "半ば": 5, "中頃": 5, "後半": 8}[part])
    return out


def _month_days(text: str) -> set[tuple[int, int]]:
    out = {(int(m), int(d)) for m, d in _MONTH_DAY.findall(text)}
    out |= {(int(m), int(d)) for _, m, d in _NUMERIC_DATE.findall(text)}
    out |= {(int(m), int(d)) for m, d in _SLASH_DAY.findall(text)}
    out |= {(int(m), int(d)) for m, d in _WEEK_DAY.findall(text)}
    out |= {(int(m), int(d)) for m, d in _MISTYPED_DAY.findall(text)}  # (fork)
    for month, *days in _LISTED_DAYS.findall(text):
        out |= {(int(month), int(day)) for day in days}
    out |= {(_month_number(m), int(d)) for m, d in _EN_DATE.findall(text)}
    out |= {(_month_number(m), int(d)) for d, m in _EN_DATE_REVERSED.findall(text)}
    if re.search("元日|元旦", text):
        out.add((1, 1))
    if "大晦日" in text:
        out.add((12, 31))
    return out


def _month_number(name: str) -> int:
    return next(i for i, full in enumerate(_MONTH_NAMES, 1) if full.startswith(name.lower()[:3]))


# ---------- (fork) 年份、日期、年龄之外的一般数字 ----------

_CN_RUN = re.compile("[零〇一二两兩三四五六七八九十百千万]+")
_PLAIN_INT = re.compile(r"\d+")
# 换个说法就没了或多出数字的惯用写法 (「24時間」全天候、「180度」彻底改变、「69」体位、「100点」满分、「半ば」、年号): 原文、译文两边都不算.
_UNCOUNTED = re.compile(
    rf"24\s*(?:時間|時|小时|小時|[hH])|(?:180|360)\s*度|69(?=\s*(?:式|体位|姿势|の|的))|100\s*(?:点|分|發|%)|[①-⑳]"
    rf"|\d+\s*(?:歳|才|岁|代)?\s*(?:前半|半ば|中頃|後半)|(?:{'|'.join(_ERAS)})\s*\d{{1,2}}\s*年?"
)
_HALF_AGE = re.compile(r"(\d0)\s*(?:歳|才)\s*(前半|半ば|中頃|後半)")
_CLOCK = re.compile(r"(1[3-9]|2[0-4])\s*(?:時|时|:00)")
_DOT_GROUPED = re.compile(r"(?<=[￥¥]\d{2})\.(?=\d{3}(?!\d))|(?<=[￥¥]\d)\.(?=\d{3}(?!\d))")


def _chinese_numbers(text: str) -> set[int]:
    """中文数字写法的值: 整段按十百千万读, 再加每个单字 (「八九次」是 8 和 9)."""
    out: set[int] = set()
    for run in _CN_RUN.findall(text):
        total = section = digit = 0
        for char in run:
            if char in _DIGITS:
                digit = _DIGITS[char]
                out.add(digit)
            elif char == "万":
                out.add(section + digit)  # 「5000万」原文与「五千万」对得上
                total += (section + digit or 1) * 10000
                section = digit = 0
            else:
                section += (digit or 1) * {"十": 10, "百": 100, "千": 1000}[char]
                digit = 0
        out.add(total + section + digit)
    return out


def _is_year(number: int) -> bool:
    return 1900 <= number <= 2099


def _folded(text: str) -> str:
    """NFKC; 带圈序号先去掉 (归一后会和后面的数连成一个数)."""
    return unicodedata.normalize("NFKC", re.sub("[①-⑳]", " ", text))


def _plain(text: str) -> str:
    """``_normalize`` 之前先去掉惯用写法与价格里的点分位."""
    return _normalize(_UNCOUNTED.sub(" ", _DOT_GROUPED.sub("", _folded(text))))


def _other_number_issues(translated: str, source: str) -> list[Issue]:
    """原文的数字在译文里没了 (先用、再试), 或译文多出原文推不出的两位以上数字 (不采用). 年份由年份那几条查."""
    src, dst = _plain(source), _plain(translated)
    whole = _normalize(_DOT_GROUPED.sub("", _folded(source)))  # 原文有没有: 惯用写法里的数也算有
    have = _numbers(whole) | _chinese_numbers(whole)
    have |= {int(d) + {"前半": 2, "半ば": 5, "中頃": 5, "後半": 8}[p] for d, p in _HALF_AGE.findall(source)}
    lowered = src.lower()
    have |= {i for i, month in enumerate(_MONTH_NAMES, 1) if re.search(rf"\b{month[:3]}", lowered)}
    shown = _numbers(dst) | _chinese_numbers(dst)
    found: list[Issue] = []
    counted = {int(n) for n in _PLAIN_INT.findall(src)}
    counted -= {int(n) for n in _CLOCK.findall(src) if int(n) - 12 in shown}  # 「19時」译成「晚上7点」
    short = {n % 100 for n in shown if _is_year(n)}
    kept = _normalize(_DOT_GROUPED.sub("", _folded(translated)))  # 丢没丢: 与原文那边一样, 惯用写法里的数也算有
    missing = counted - shown - _numbers(kept) - _chinese_numbers(kept)
    settings = tunables.llm_settings()
    min_lost = settings.check_min_lost_number
    if lost := sorted(n for n in missing if n >= min_lost and not _is_year(n) and n not in short):
        found.append(Issue("number_lost", False, str(lost[0])))
    written = {int(n) for n in _PLAIN_INT.findall(dst)}
    if invented := sorted(
        n
        for n in written - have
        if n >= settings.check_min_invented_number
        and not _is_year(n)
        and not any(h % 100 == n for h in have if _is_year(h))
    ):
        found.append(Issue("number_invented", True, str(invented[0])))
    return found


def _number_issues(translated: str, source: str) -> list[Issue]:
    src, dst = _normalize(source), _normalize(translated)
    found: list[Issue] = []
    if match := _BAD_DATE.search(unicodedata.normalize("NFKC", translated)):
        found.append(Issue("bad_date", True, match[0]))
    have, shown = _numbers(src), _numbers(dst)
    years = {int(y) for y in _WRITTEN_YEAR.findall(dst)} | {int(y) for y, _, _ in _NUMERIC_DATE.findall(dst)}
    short = {int(y) for y in re.findall(r"(?:'|(?<!\d))(\d\d)(?=年)", src) + re.findall(r"'(\d\d)(?!\d)", src)}
    if invented := sorted(y for y in years - have if y % 100 not in short):
        found.append(Issue("year_invented", True, str(invented[0])))
    pairs, bare = _month_days(src), {int(d) for d in _BARE_DAY.findall(src)}
    months = {m for m, _ in pairs} | {int(m) for m in re.findall(r"(?<!\d)(\d{1,2})\s*月", src)}
    for month, day in sorted({(int(m), int(d)) for m, d in _MONTH_DAY.findall(dst)}):
        if (month, day) not in pairs and not (day in bare and month in months):
            found.append(Issue("date_invented", True, f"{month}月{day}日"))
            break
    ages = {int(a) for a in _AGE.findall(dst) if int(a) >= _MIN_AGE}
    if invented := sorted(ages - have):
        found.append(Issue("age_invented", True, str(invented[0])))
    wanted_ages = {int(a) for a in _AGE.findall(src)} | {int(a or b) for a, b in _EN_AGE.findall(src)}
    wanted_ages = {a for a in wanted_ages if a >= _MIN_AGE}
    if lost := sorted(wanted_ages - shown):
        found.append(Issue("age_lost", False, str(lost[0])))
    wanted = {int(y) for y in _WRITTEN_YEAR.findall(src)} - {
        _ERAS[e] for e in _ERAS if e in src
    }  # 提到年号时它的起算年可能只是说明
    if lost := sorted(y for y in wanted - shown if y % 100 not in shown):
        found.append(Issue("year_lost", False, str(lost[0])))
    found += _other_number_issues(translated, source)  # (fork)
    return found


# ---------- 漏句与整句没译 ----------

_SENTENCE_END = re.compile(r"(?<=[。！？!?♪…])|(?<=[A-Za-z]{2}\.)(?=\s)|\n+")
_HIRA = re.compile("[ぁ-ゖ]")
_KANA = re.compile("[ぁ-ゖァ-ヺｦ-ﾟ]")
_HAN = re.compile("[㐀-䶿一-鿿々]")
_QUOTED = re.compile(
    r"「[^「」]{0,300}」|『[^『』]{0,300}』|《[^《》]{0,300}》|〈[^〈〉]{0,200}〉|“[^“”]{0,300}”|【[^【】\n]{0,200}】|"
    r"‘[^‘’]{0,200}’|\"[^\"\n]{0,200}\"|(?<![A-Za-z])'[^'\n]{0,200}'"
)
_PAREN = re.compile(r"[（(](?:[^（）()]|[（(][^（）()]{0,120}[）)]){0,300}[）)]")
_CHINESE_WORDS = re.compile(
    "有(?![ぁ-ゖ名])|的(?![なにだ])|[是她这们为并于曾]|过(?![ぁ-ゖ去])|他(?![のに人])|了(?![ぁ-ゖ解承])"
)
_TITLE_END = re.compile("(?:デビュー|解禁)[。．]$")
_MIN_MISSING_SENTENCES = 6
_MISSING_RATIO = 0.45
_MISSING_RATIO_LATIN = 0.25


def _sentences(text: str) -> list[str]:
    return [s for s in (p.strip() for p in _SENTENCE_END.split(text)) if len(re.sub(r"[\W_]+", "", s)) >= 4]


def _missing_sentences(translated: str, source: str) -> list[Issue]:
    before, after = len(_sentences(source)), len(_sentences(translated))
    if before < _MIN_MISSING_SENTENCES or after * 2 >= before:
        return []
    length = len(re.sub(r"[\W_]+", "", source))
    limit = _MISSING_RATIO if _KANA.search(source) or _HAN.search(source) else _MISSING_RATIO_LATIN
    if len(re.sub(r"[\W_]+", "", translated)) >= limit * length:
        return []
    return [Issue("sentences_missing", True, f"{before}->{after}")]


def _bare(text: str, keep: Iterable[str]) -> str:
    """去掉引号、书名号、括号里的名称与要保留的名字: 剩下的才看是不是日文."""
    text = _QUOTED.sub("□", text)
    text = _PAREN.sub("", text)
    for name in sorted(keep, key=len, reverse=True):
        text = compiled_term(name).sub("□", text)
    return text


def _untranslated_sentences(translated: str, keep: Iterable[str]) -> list[Issue]:
    """整句仍是日文: 以句号收尾、假名占比高、没有中文虚词. 作品名多半不以句号收尾 (以「デビュー。」「解禁。」收尾的按作品名)."""
    for sentence, closed in _clauses(_bare(translated, keep)):
        if not (closed or sentence.endswith(("。", "．"))):
            continue
        if _TITLE_END.search(sentence) or _CHINESE_WORDS.search(sentence):
            continue
        hira, han = len(_HIRA.findall(sentence)), len(_HAN.findall(sentence))
        if hira >= 6 and hira / (hira + han) >= 0.3:
            return [Issue("sentence_untranslated", True, sentence[:30])]
    return []


# (fork) 社交资料式的简介用图标分句, 句末没有句号: 图标 (Unicode 的 So 类) 之间的一段当一句
_PICTURE = re.compile("[\U0001f000-\U0001faff\u2600-\u27bf][\ufe0f\u200d]*")


def _clauses(text: str) -> list[tuple[str, bool]]:
    """``(句子, 是否由图标隔出)``."""
    found: list[tuple[str, bool]] = []
    for sentence in _sentences(text):
        parts = [p.strip() for p in _PICTURE.split(sentence)]
        boxed = len(parts) > 1
        found += [(p, boxed) for p in parts if p]
    return found


def japanese_sentences(text: str) -> list[str]:
    """中文文字里整句仍是日文的那些句子 (原样, 可直接在 ``text`` 里替换)."""
    return [s for s, closed in _clauses(text) if _untranslated_sentences(f"🩵{s}" if closed else s, ())]


# ---------- 简介开头的名字读音 ----------

# 简介开头「名字（读音、生日）は…」: 主语后第一个括号. 句号、引号之后的括号 (事务所名、栏目名) 不算.
_OPENING = re.compile(
    r"^\s*[^。！？、，,「」『』（()）\n]{1,40}?[（(](?P<inner>[^（）()]*(?:[（(][^（）()]*[）)][^（）()]*)*)[）)]"
)
_SEGMENT = re.compile(r"[^、，,；;/／]+")
_DIGIT = re.compile(r"\d")
_KANA_READING = re.compile(r"[ぁ-ゖァ-ヺー・･=＝ 　]+")
_LANGUAGE_LABEL = re.compile(r"(?:日语|日語|日文|英语|英語|英文名?|读音|讀音|假名)\s*[:：]\s*")
_FIELD_LABELS = frozenset(["生年月日", "出生年月日", "出生日期", "生日", "出生", "生于", "生於"])
_ADDED_LABELS = (
    (re.compile(r"(?:日语|日語|日文)\s*[:：]"), re.compile("日本語|日語|日语|日文")),
    (re.compile(r"(?:英语|英語)\s*[:：]"), re.compile("英語|英语|英文")),
)


def _opening_segments(text: str) -> list[tuple[int, int, str]]:
    """开头括号里第一个数字之前的各段 ``(起, 止, 文字)``; 没有这样的括号为空."""
    match = _OPENING.match(text)
    if match is None:
        return []
    inner = match["inner"]
    digit = _DIGIT.search(inner)
    found: list[tuple[int, int, str]] = []
    for part in _SEGMENT.finditer(inner[: digit.start()] if digit else inner):
        word = part[0].strip(" 　-–—~〜")
        if word:
            begin = match.start("inner") + part.start() + part[0].index(word)
            found.append((begin, begin + len(word), word))
    return found


def opening_readings(text: str) -> list[str]:
    """演员简介开头写的名字读音 (主语后第一个括号里的纯假名段)."""
    return [
        word
        for _, _, word in _opening_segments(text)
        if _KANA_READING.fullmatch(word) and len(_KANA.findall(word)) >= 2
    ]


def _rewritten_reading(translated: str, source: str) -> tuple[int, int, str] | None:
    """译文开头括号里顶替了原文读音的那一段 ``(起, 止, 原文读音)``: 原文是假名, 译文成了原文没有的汉字或拉丁字母."""
    readings = opening_readings(source)
    if len(readings) != 1 or squash(readings[0]) in squash(translated):
        return None
    squashed = squash(source)
    for begin, end, word in _opening_segments(translated):
        bare = _LANGUAGE_LABEL.sub("", word, count=1)
        if squash(bare) in squashed:
            continue
        if bare.startswith("原名") or bare in _FIELD_LABELS or not (_HAN.search(bare) or re.search("[A-Za-z]", bare)):
            return None
        return begin, end, readings[0]
    return None


def restore_reading(translated: str, source: str) -> str | None:
    """把被改写的读音换回原文写法; 位置定不下来 (读音没被改写、或认不出是哪一段) 时返回 ``None``."""
    place = _rewritten_reading(translated, source)
    if place is None:
        return None
    begin, end, reading = place
    return translated[:begin] + reading + translated[end:]


# (fork) 引号或行首的「名字（读音）」: 旧艺名、别人的名字
_NAMED_READING = re.compile(
    r"(?:^|(?<=[「『“\n]))(?P<name>[^「」『』“”（）()\n、。，,]{2,12}?)\s*[（(](?P<reading>[ぁ-ゖー・ 　]{3,30})[）)、,]"
)


_LONG_TITLE = re.compile("[『《][^』》]{8,}[』》]")
_NOT_NAME = re.compile(r"[0-9０-９：:－\-&＆]|[にはがをで]\s?[一-鿿ァ-ヺ]")
"""(fork) 行首抓到的常带着前面的话 (「2003年に伊沢涼子」「旧芸名は前田 優希」): 含这些的不当名字."""


def _is_read_name(name: str, reading: str) -> bool:
    if not name or len(_KANA.findall(reading)) < 3 or _NOT_NAME.search(name):
        return False
    bare = re.sub("[ 　・]", "", name)
    if not re.fullmatch("[ァ-ヺー]+", bare):
        return True
    # 片假名名字: 括号里得是它的读音, 否则是简称一类 (「…プラシーボ（あにぷら）」)
    hiragana = "".join(chr(ord(c) - 0x60) if "ァ" <= c <= "ヶ" else c for c in bare)
    return hiragana == re.sub("[ 　・]", "", reading)


def named_readings(text: str) -> list[tuple[str, str]]:
    """(fork) 引号里或行首写着的 ``(名字, 平假名读音)``: 片假名注音多是团体、厂牌名, 不算."""
    found = [(m["name"].strip(), m["reading"].strip()) for m in _NAMED_READING.finditer(text)]
    return [(name, reading) for name, reading in found if _is_read_name(name, reading)]


def _swapped_reading(translated: str, source: str) -> str | None:
    """(fork) 原文「名字（读音）」在译文里名字还在、括号里换成了原文没有的汉字 / 假名 / 拉丁字母."""
    squashed = squash(source)
    for name, _reading in named_readings(source):
        if not _KANA.search(name) and not _HAN.search(name):
            continue  # 罗马字的多是团体、厂牌名, 括号里译成中文不算改读音
        for match in re.finditer(rf"{re.escape(name)}\s*[（(]([^（）()\n、，,]{{2,30}})[）)、，,]", translated):
            inner = match[1].strip()
            if squash(inner) not in squashed and not _DIGIT.search(inner):
                return inner
    return None


def _bio_issues(translated: str, source: str) -> list[Issue]:
    found: list[Issue] = []
    if place := _rewritten_reading(translated, source):
        found.append(Issue("reading_rewritten", False, translated[place[0] : place[1]]))
    elif swapped := _swapped_reading(translated, source):  # (fork)
        found.append(Issue("reading_rewritten", False, swapped))
    for added, present in _ADDED_LABELS:
        if (match := added.search(translated)) and not present.search(source):
            found.append(Issue("label_added", False, match[0]))
            break
    return found


# ---------- 名字与零散假名 ----------

_KANA_NAME = re.compile(
    r"(?:(?<![ぁ-ゖァ-ヺー一-鿿々])|(?<=[一-鿿々][はのと]))([ぁ-ゖ]{2,5}(?<![のをたる])|(?<![ァ-ヺー])[ァ-ヺー]{2,7})(?=ちゃん|さん|くん|様(?!々)|先生)"
)
_NOT_NAMES = frozenset(
    [
        "お母",
        "お父",
        "お姉",
        "お兄",
        "おじ",
        "おば",
        "おい",
        "おく",
        "たく",
        "みな",
        "みんな",
        "かあ",
        "とう",
        "ねえ",
        "にい",
        "じい",
        "ばあ",
        "おとう",
        "おかあ",
        "おねえ",
        "おにい",
        "おじい",
        "おばあ",
        "むすめ",
        "むすこ",
        "おきゃく",
        "おまわり",
        "ごしゅじん",
        "だんな",
        "よめ",
        "しゅうと",
        "あか",
        "ぼう",
        "こ",
        "おまえ",
        "あなた",
        "がん",
        "ひっさつ",
    ]
)
_ZH_NICKNAME = re.compile("([一-鿿]{1,3})(?:酱|小姐|君(?![主王]))")
_RUN = re.compile(r"[ぁ-ゖァ-ヺー]{2,}")
_CLAUSE_END = re.compile(r"[。！？!?，,、；;\n]+")
_READING = re.compile(r"[（(][ぁ-ゖァ-ヺー・\s]{2,30}[）)]")
_PREDICATE = re.compile("ます|ました|ません|です|でした|ください|ている|ていた|される|られる")


_CALLED = re.compile(f"(?<=..)(?:{HONORIFICS}|ちゃ)$")
_KANA_ONLY = re.compile("[ぁ-ゖァ-ヺー]+")
_HER = re.compile("她(?!们)")
"""译句里单指女演员本人的写法: 名换成代词不算改写."""


def _missed_before(name: str, text: str) -> list[int]:
    """以前的换占位符匹配式认不到、现在认得到的各处起点: 那时送翻译的就是原名, 模型才写得成别的字."""
    old = {m.start() for m in re.finditer(term_pattern(name, False), text)}
    return [m.start() for m in compiled_term(name).finditer(text) if m.start() not in old]


def _kana_rewritten(name: str, translated: str, source: str) -> bool:
    if not _missed_before(name, source) or squash(translated).count(name) >= len(compiled_term(name).findall(source)):
        return False
    before, after = _sentences(source), _sentences(translated)
    if len(before) != len(after):
        return True
    pattern = compiled_term(name)
    pairs = [(a, b, squash(b).count(name), len(pattern.findall(a))) for a, b in zip(before, after, strict=True)]
    if any(got > had for _, _, got, had in pairs):
        return True  # 句数相同但拆法不同, 逐句对不上 (某句译文里这个名比原句还多): 按总次数判
    return any(got < had and _missed_before(name, a) and not _HER.search(b) for a, b, got, had in pairs)


def rewritten_names(translated: str, source: str, keep: Iterable[str], *, stored: bool = False) -> list[str]:
    """(Q602) 名字别处保住了、少掉的那处被改写的名字. 只查在不在看不出这种, 要按出现次数.

    - 汉字名: 少了几处, 而译文里有它的简体写法 (原文没有): 任何时候都算.
    - 假名名, 只查库里已有的译文 (``stored``): 原名有一处是以前的匹配式认不到的 (原样送给了模型), 译文里这个名又比原文少;
      原文与译文逐句对得上时逐句看, 那一句的译句用单指她的代词代替的不算.
      刚翻出来的译文不按这条: 名字是换成占位符送翻译的, 模型写不出别的字, 少掉的只会是省略主语, 重问白花调用."""
    plain_source, plain = squash(source), squash(translated)
    found: list[str] = []
    for name in dict.fromkeys(squash(_CALLED.sub("", n.strip())) for n in keep):
        if not name or name not in plain:
            continue  # 整个没了的由 ``name_lost`` 管
        if _KANA_ONLY.fullmatch(name):
            if stored and _kana_rewritten(name, translated, source):
                found.append(name)
            continue
        # (Q602) 日文新字体 (亜) zhconv 不认, 先折成简体
        simplified = zhconv.convert(name.translate(SHINJITAI_FOLD), "zh-cn")
        if (
            simplified != name
            and simplified in plain
            and simplified not in plain_source
            and plain.count(name) < plain_source.count(name)
        ):
            found.append(name)
    return found


def _name_issues(translated: str, source: str, keep: list[str], *, stored: bool = False) -> list[Issue]:
    squashed = squash(translated)
    found: list[Issue] = []
    lost = [n for n in keep if compiled_term(n).search(source) and squash(n) not in squashed]
    if lost:
        found.append(Issue("name_lost", False, lost[0]))
    if rewritten := rewritten_names(translated, source, keep, stored=stored):
        found.append(Issue("name_rewritten", False, rewritten[0]))
    known = zhconv.convert(source, "zh-cn") + source
    if all(match in known for match in _ZH_NICKNAME.findall(translated)):
        return found  # 没有冒出原文没有的「某某小姐 / 酱」
    for name in dict.fromkeys(_KANA_NAME.findall(_LONG_TITLE.sub(" ", source))):  # (fork) 作品名里的不算人名
        if (
            name.endswith("っ")
            or name in _NOT_NAMES
            or name in translated
            or is_genre_word(name)
            or is_common_katakana(name)
        ):
            continue
        if not any(i.code == "name_rewritten" for i in found):
            found.append(Issue("name_rewritten", False, name))
        break
    return found


def _is_reduplication(run: str) -> bool:
    stem = run.rstrip("ー")
    half = len(stem) // 2
    return half >= 2 and len(stem) % 2 == 0 and stem[:half] == stem[half:]


def _stray_words(translated: str, source: str, keep: list[str]) -> list[Issue]:
    """中文里夹着的假名: 专有名词留着; 类别词、常见外来语、拟声叠词、整截句子算没译. 只查主体是中文的小句."""
    text = _READING.sub(" ", _QUOTED.sub(lambda m: " " if m[0][1:-1] in source else m[0], translated))
    for name in sorted(keep, key=len, reverse=True):
        text = compiled_term(name).sub(" ", text)
    for clause in _CLAUSE_END.split(text):
        if len(_HAN.findall(clause)) <= 2 * len(_KANA.findall(clause)):
            continue
        for run in _RUN.findall(clause):
            if _is_reduplication(run) or is_genre_word(run) or is_common_katakana(run) or _PREDICATE.search(run):
                return [Issue("kana_left", False, run)]
    return []


def check_translation(
    translated: str,
    source: str,
    target: Language,
    keep: Iterable[str] = (),
    *,
    bio: bool = False,
    stored: bool = False,
) -> list[Issue]:
    """``translated`` 作为 ``source`` 的译文有哪些毛病 (空 = 合格). ``keep`` 是要原样保留的名字 (原文写法).

    ``bio`` = 演员简介: 另查开头的名字读音与多出来的语言标签.
    ``stored`` = 查的是库里已有的译文 (不是刚翻出来的), 见 ``rewritten_names``.

    ``source`` 可以是带占位符的送翻译写法 (那时占位符是合法的, 由调用方另核对)."""
    found = _leftovers(translated, source)
    if not is_chinese_target(target):
        return found
    names = [n for n in dict.fromkeys(n.strip() for n in keep) if n]
    if translated.strip() != source.strip():
        found += _number_issues(translated, source)
        found += _missing_sentences(translated, source)
        found += _name_issues(translated, source, names, stored=stored)
        found += _stray_words(translated, source, [*names, *opening_readings(source)] if bio else names)
        if bio:
            found += _bio_issues(translated, source)
    found += _untranslated_sentences(translated, names)
    return found
