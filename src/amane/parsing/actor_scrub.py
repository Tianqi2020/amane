"""影片演员名的清洗入口 (``MediaMetadata`` 构造时调用, 所有来源共用): 去附加标记 / 装饰 / 同名区分年份, 拆连写的两个人,
滤掉不是人名的东西 (人数描述、描述词、只有首字母的匿名素人).

占位符 (``-`` ``＊＊＊`` ``[[]]`` ``不明`` 等) 的判定在 ``parsing/placeholder.py``; 本模块在它之上再加:

- 附加标记: 名字结尾的 ``[TS]`` 之类方括号标签去掉, 标记名记下 (``ScrubResult.marks``, 供变性者标记当证据, 见追溯注记);
- 装饰符号: 名字结尾的 ``♪ ★ ☆ ♡ ♥`` 去掉; 名字本身的标点保留 (``るるちゃ。`` 是真实艺名);
- 同名区分年份: ``高瀬りな2020`` / ``松嶋葵（2014）`` / ``佐々木玲奈(2013)`` 是 javdb 等站为区分同名的人加的, 展示名去掉年份,
  原写法记进 ``ScrubResult.years``; 库里另有同名不同人时由聚合恢复带年份的写法 (``aggregate/engine.py``);
- 人数描述: ``総勢3人`` ``3名`` ``他5名`` ``ほか計5名``, 描述词加人数 (``素人4名`` ``女優 3名`` ``素人女性4名`` ``素人四名``),
  以及以阿拉伯数字 + 人 / 名结尾的 (``人妻１２名`` ``女優10人``: 片商官网的占位署名);
  前面是人名的「○○ほか計N名」「○○他多数」(wiki 的署名写法) 不在这里动, 由聚合读来源时的 ``crawlers/cast_names.py`` 清洗 (第一层保留原样);
- 描述词: ``黒人`` ``白人`` ``外国人`` ``汁男優`` ``汁系`` ``男優`` ``女優`` ``男性`` ``女性``, 以及标为男性的 ``ザーメン○○``;
- 匿名素人: 名字里有单个拉丁字母且以ちゃん / さん结尾 (``A・Mさん`` ``池袋Rちゃん``); ``さくらちゃん`` 没有拉丁字母, 保留;
- 连写: ``カナ＆ミホ`` 按 ``＆`` / ``&`` / ``、`` / 连续两个以上的 ``・`` 拆成几个名字 (各段至少 2 字、没有数字、不是占位词才拆); 外国名字里的单个 ``・`` 不拆; 括号里的分隔符不拆 (``晶エリー（新井エリー、大沢佑香）`` 是一个人带两个旧名);
- 符号残片: 不含汉字假名、字母不到 2 个、夹着符号字符 (颜文字 ``(≥o≤)`` 之类) 的滤掉; 单个字母 (``A``)、字母加数字是真实艺名或代号, 保留.
"""

import re
import unicodedata
from collections.abc import Sequence
from dataclasses import dataclass, field

from ..enums import ActorGender
from ..utils.name_key import has_han_or_kana
from .actor_name import normalize_actor_name, split_outside_brackets
from .placeholder import is_placeholder

DESCRIPTOR_WORDS: frozenset[str] = frozenset(
    {
        "黒人",
        "黑人",
        "白人",
        "外国人",
        "汁男優",
        "汁男优",
        "汁系",
        "男優",
        "男优",
        "女優",
        "女优",
        "男性",
        "女性",
        "素人女性",
        "素人男性",
        "素人娘",
        "素人女優",
        "素人女优",
        "他多数",
        "ほか多数",
    }
)
"""描述词 (含「男優」「女優」「男性」「女性」这类泛称). 测试夹具里原先把「男優」当男演员名用的, 已改成「男優甲」."""
_MALE_DESCRIPTOR_PREFIXES = ("ザーメン",)

_TAG = re.compile(r"\s*[\[［]\s*([A-Za-zＡ-Ｚ]{1,3}|ニューハーフ|男の娘)\s*[\]］]\s*$")
_DECORATION = re.compile(r"[\s♪♫♬★☆♡♥❤❣☆]+$")
_YEAR_PAREN = re.compile(r"\s*[（(]\s*((?:19|20)\d{2})\s*[）)]\s*$")
_YEAR_BARE = re.compile(r"(?<=[^\d\s])((?:19|20)\d{2})$")
_NUM = r"[0-9０-９一二三四五六七八九十]+"
_COUNT_PREFIXES = "|".join(
    re.escape(word)
    for word in sorted(
        {*DESCRIPTOR_WORDS, "素人", "総勢で", "総勢", "ほか計", "他計", "ほか", "他", "計"}, key=len, reverse=True
    )
)
_COUNT = re.compile(rf"^(?:{_COUNT_PREFIXES})?\s*{_NUM}\s*[人名]$")
"""整个名字就是人数描述 (可带描述词前缀, 汉数字也算)."""
_COUNT_TAIL = re.compile(
    r"\s*(?P<others>(?:ほか|他)?\s*(?:計|合計|総勢)?)\s*(?P<n>[0-9０-９]+|[一二三四五六七八九十]+)\s*[人名]$"
)
"""结尾是人数: 前面不是人名的 (「素人ほか計4名」) 或以阿拉伯数字结尾的 (「人妻１２名」) 整个是人数描述; 前面是人名加「ほか / 他」的留给 ``cast_names``."""
_LATIN_SINGLE = re.compile(r"(?<![A-Za-z])[A-ZＡ-Ｚ](?![A-Za-z])")
_ANON_SUFFIX = ("ちゃん", "さん")
_JOIN = re.compile(r"\s*(?:[＆&、]|・{2,})\s*")


@dataclass
class ScrubResult:
    """一个来源名字的清洗结果: ``names`` 为 0 个 (滤掉)、1 个或多个 (拆开)."""

    names: list[str] = field(default_factory=list)
    reason: str | None = None
    """滤掉时的原因; 没滤掉为 ``None``."""
    marks: list[str] = field(default_factory=list)
    """去掉的附加标记 (``TS``)."""
    years: list[str] = field(default_factory=list)
    """去掉了同名区分年份的原写法."""


def _is_person_like(part: str) -> bool:
    return len(part) >= 2 and not any(ch.isdigit() for ch in part) and not is_placeholder(part)


def _is_symbol_debris(text: str) -> bool:
    categories = [unicodedata.category(ch) for ch in text]
    letters = sum(1 for c in categories if c.startswith("L"))
    return letters < 2 and any(c.startswith("S") for c in categories) and not has_han_or_kana(text)


def scrub_actor_name(name: str, gender: ActorGender = ActorGender.UNKNOWN) -> ScrubResult:
    """清洗一个演员名, 见模块说明. 幂等."""
    result = ScrubResult()
    text = name.strip()
    while (match := _TAG.search(text)) is not None and text[: match.start()].strip():
        result.marks.append(match.group(1))
        text = text[: match.start()].strip()
    stripped = _DECORATION.sub("", text)
    if stripped:
        text = stripped
    for pattern in (_YEAR_PAREN, _YEAR_BARE):
        match = pattern.search(text)
        if match is not None and len(text[: match.start()].strip()) >= 2:
            result.years.append(text)
            text = text[: match.start()].strip()
            break
    if is_placeholder(text):
        result.reason = "placeholder"
        return result
    if _COUNT.match(text):
        result.reason = "head_count"
        return result
    if (tail := _COUNT_TAIL.search(text)) is not None:
        prefix = text[: tail.start()].strip()
        others = bool(tail.group("others").strip())
        if not (others and _is_person_like(prefix)) and (
            others or tail.group("n")[0] in "0123456789０１２３４５６７８９"
        ):
            result.reason = "head_count"
            return result
    if text in DESCRIPTOR_WORDS or (gender is ActorGender.MALE and text.startswith(_MALE_DESCRIPTOR_PREFIXES)):
        result.reason = "descriptor"
        return result
    if text.endswith(_ANON_SUFFIX) and _LATIN_SINGLE.search(text):
        result.reason = "anonymous_initial"
        return result
    if _is_symbol_debris(text):
        result.reason = "symbol_debris"
        return result
    parts = [part.strip() for part in split_outside_brackets(text, _JOIN) if part.strip()]
    if len(parts) > 1 and all(_is_person_like(part) for part in parts):
        result.names = list(dict.fromkeys(parts))
        return result
    result.names = [text]
    return result


_PAREN_OPEN = "（("
_PAREN_CLOSE = "）)"
_FRAGMENT_JOIN = "、"
_FRAGMENT_MAX = 6


def _paren_balance(text: str) -> int:
    return sum(1 for ch in text if ch in _PAREN_OPEN) - sum(1 for ch in text if ch in _PAREN_CLOSE)


def rejoin_bracket_fragments(names: Sequence[str]) -> list[list[int]]:
    """(fork) 旧版清洗把「现名（旧名、旧名）」按括号里的「、」拆成括号不配对的两三段 (``晶エリー（新井エリー`` + ``大沢佑香）``), 存进了来源快照;
    读快照时按这个特征接回去: 一段开着括号 (左括号多于右括号)、紧跟的几段里补上右括号, 合起来恰好配对, 就是同一个名字被拆开了.

    返回要合并的下标组 (每组至少 2 个、连续); 不满足条件的段不动. 接回去的写法用 ``、`` 连接 (``join_bracket_fragments``).
    """
    groups: list[list[int]] = []
    i = 0
    while i < len(names):
        balance = _paren_balance(names[i])
        if balance > 0:
            run = [i]
            for j in range(i + 1, min(len(names), i + _FRAGMENT_MAX)):
                step = _paren_balance(names[j])
                if balance + step < 0:
                    break
                run.append(j)
                balance += step
                if balance == 0:
                    break
            if balance == 0 and len(run) > 1:
                groups.append(run)
                i = run[-1] + 1
                continue
        i += 1
    return groups


def join_bracket_fragments(parts: Sequence[str]) -> str:
    """``rejoin_bracket_fragments`` 找出的几段合成一个名字."""
    return _FRAGMENT_JOIN.join(part.strip() for part in parts)


def restore_split_names(names: Sequence[str], records: Sequence[str]) -> list[tuple[list[int], str]]:
    """(fork) 先按追溯记录 (``actors_rewritten``: ``原文→甲＆乙``) 把旧规则拆开的名字接回原文, 再用括号配对推断兜底.

    记录里「箭头右边」的几段正好连续出现在名单里、而现行规则不再把原文拆成这几段 (规则改过了), 就换回箭头左边的原文; 原文里的分隔符 (＆ ・・ 空格) 原样保留.
    名字两边都先 ``normalize_actor_name`` 再比 (记录里的原文可能带空格). 没有记录的片 / 记录对不上的段, 用 ``rejoin_bracket_fragments`` 的括号配对推断.

    返回 ``(要合并的下标, 合并后的名字)``, 下标连续、组与组不相交.
    """
    normalized = [normalize_actor_name(name) for name in names]
    used: set[int] = set()
    out: list[tuple[list[int], str]] = []
    for record in records:
        left, _, right = record.partition("→")
        parts = [normalize_actor_name(part) for part in right.split("＆") if part.strip()]
        original = normalize_actor_name(left)
        if len(parts) < 2 or not original or scrub_actor_name(original).names == parts:
            continue  # 不是拆分记录, 或现行规则照样会拆 (不是规则改变造成的)
        for start in range(len(normalized) - len(parts) + 1):
            span = list(range(start, start + len(parts)))
            if normalized[start : start + len(parts)] == parts and not used.intersection(span):
                used.update(span)
                out.append((span, original))
                break
    for group in rejoin_bracket_fragments(names):
        if not used.intersection(group):
            used.update(group)
            out.append((group, join_bracket_fragments([names[i] for i in group])))
    return sorted(out)
