"""翻译时「原样保留」的人名保护 (演员、别名、导演).

为什么用占位符而不是只靠提示词: 模型会把假名人名擅自改成编造的汉字 (水谷あおい→水谷蔚), 或把日文汉字写法转成简体
(斎藤→斋藤); 提示词只能降低概率. 做法是翻译前把术语表里出现在原文中的名字替换成 ``⟦T1⟧`` 这类模型没有理由翻译的占位符,
译后还原. 还原的名字是从原文逐字复制的, 不会再经过简繁转换. 提示词里同时说明占位符要原样保留 (``PLACEHOLDER_NOTE``).

片商 / 系列 / 厂牌名不在这里处理: 简介要求全是中文, 它们应写成官方拉丁字母写法, 由提示词里的参考表约束 (``glossary_note``).

匹配口径: 名字字间允许一个空格 (维基写成「水谷 あおい」); 片假名开头 / 结尾的名字前后不能紧挨片假名或「ー」,
字母 / 数字开头 / 结尾的名字前后不能紧挨字母数字, 避免「ニック」命中「テクニック」; 2 个字的纯平假名名字前面不能紧挨平假名、后面要接得上助词, 3 字以上的只排除落在普通词里的 (``kana_words``); 多个名字重叠时长名优先.
原文本身带 ``⟦`` ``⟧`` 时不做替换 (无法区分), 只做译后核对.

纯函数, 不依赖数据库; 术语表由调用方收集 (``handlers/translate_terms.py``).
"""

from __future__ import annotations

import re
import unicodedata
from collections.abc import Iterable, Iterator, Sequence
from dataclasses import dataclass
from functools import lru_cache
from itertools import combinations

from .kana_words import FUNCTION_WORDS, NAME_TAIL, ordinary_word_guard
from .plot_words import maker_names

__all__ = [
    "HONORIFICS",
    "NAMES_NOTE",
    "PLACEHOLDER_NOTE",
    "GuardedText",
    "glossary_note",
    "has_placeholders",
    "is_katakana_name",
    "lost_glossary",
    "protect",
    "squash",
    "starts_a_word",
    "term_pattern",
    "unromanized_glossary",
]

_OPEN = "⟦"
_CLOSE = "⟧"
_KATA = "ァ-ヺーｦ-ﾟ"
_ALNUM = "A-Za-z0-9"
_HIRA = "ぁ-ゟ"
_SHORT_HIRAGANA = 2
"""这么短的纯平假名名字常是普通词的一截 (「つ|かな|い」「で|はな|く」), 前面要有词界; 更长的按 ``kana_words`` 排除普通词."""
_PARTICLE_BEFORE = "のとたるにく"
"""前面紧挨这些平假名时, 短平假名名字仍认作名字 (「…と」「…の」是助词或动词词尾, 「うっか|りさん」「嫌が|りな」不在其内)."""
HONORIFICS = "ちゃん|チャン|たん|さん|くん|先生"
"""紧跟在名后面的称呼."""
_CANONICAL = re.compile(rf"{_OPEN}\s*T(\d+)\s*{_CLOSE}")
# 模型常见的写法偏差: 方括号 / 黑括号、全角字母与数字. 只在编号落在本次范围内时才认.
_VARIANT = re.compile(r"([⟦⟧\[［【])\s*[TＴ]\s*([0-9０-９]+)\s*([⟧⟦\]］】])")
_FRAGMENT = re.compile(r"[⟦⟧]|(?<![A-Za-z0-9])[TＴ]([0-9０-９]{1,2})(?![A-Za-z0-9])")
"""占位符的残片: 单独的括号, 或没有完整括号的编号 (「⟦T1形⟧」「T2,」)."""

NAMES_NOTE = "文中直接写出的人名也保持原写法, 不要把假名人名转写成汉字, 不要把日文汉字改成简体."
"""追加到系统提示词的人名说明 (原文里没有占位符时只带这一句: 提到占位符, 小模型会在译文里照抄一个 ``⟦T1⟧``)."""

PLACEHOLDER_NOTE = (
    f"文中形如 {_OPEN}T1{_CLOSE} 的标记是人名的占位符, 必须在译文中原样保留 "
    f"(包括 {_OPEN}{_CLOSE} 与编号), 不要翻译、改写、删除、合并或重复, 位置按译文语序自然放置. " + NAMES_NOTE
)
"""追加到系统提示词的占位符说明."""


def glossary_note(names: Sequence[str]) -> str:
    """片商 / 系列 / 厂牌名的参考表说明 (追加到系统提示词); 没有名字时为空串."""
    if not names:
        return ""
    return (
        "文中出现的片商、系列、厂牌名: " + "、".join(sorted(set(names))) + ". 译文是中文, 这些名字不要音译成汉字 "
        "(例如不要把マドンナ写成玛当劳), 写成官方的拉丁字母写法或通行写法, 没有通行写法时保持原文."
    )


def unromanized_glossary(translated: str, glossary: Sequence[str]) -> list[str]:
    """参考表里的片假名名字在译文里既没有原样出现、译文也没有任何拉丁字母单词 (≥3 个字母) 的: 很可能被音译成了汉字
    或被丢掉. 只供记警告, 不判失败 (无法区分「音译」与「省略」, 译文里有拉丁单词时也无法确认是不是这个名字)."""
    if re.search(r"[A-Za-z]{3,}", translated):
        return []
    return [n for n in glossary if is_katakana_name(n) and n not in translated]


def lost_glossary(translated: str, glossary: Sequence[str]) -> list[str]:
    """(fork) 参考表 (原文里出现的片商 / 系列 / 厂牌名) 里译文没有原样保留的名字: 用户规则「专名翻不好留日文」, 片名式的系列名
    (「素人ホイホイえろきゅん」被意译成别的) 必须原样留在译文里. 全片假名的名字 (マドンナ) 允许写成拉丁字母 / 通行写法 (``unromanized_glossary`` 只记警告),
    不在这里判; 片商名换过写法再送的 (``plot_words.maker_names``), 译文写成那个写法也算保留; 只含 1~2 个字的名字太短, 容易与普通词撞上, 也不判."""
    return [
        name
        for name in dict.fromkeys(n.strip() for n in glossary)
        if len(name) >= 3
        and not is_katakana_name(name)
        and not any(re.search(term_pattern(n), translated) for n in (name, maker_names(name)))
    ]


def has_placeholders(text: str) -> bool:
    """文本里是否带占位符 (翻译器据此给系统提示词追加占位符说明)."""
    return _CANONICAL.search(text) is not None


def is_katakana_name(name: str) -> bool:
    """名字是否全由片假名 (含长音符) 组成."""
    return bool(name) and re.fullmatch(f"[{_KATA}]+", name) is not None


def _guard(char: str) -> str | None:
    """名字一端的字符所属文字种类对应的词边界字符类; 汉字与平假名没有边界要求."""
    if re.match(f"[{_KATA}]", char):
        return _KATA
    if re.match(f"[{_ALNUM}]", char):
        return _ALNUM
    return None


@lru_cache(maxsize=8192)
def term_pattern(term: str, after_kanji: bool = True) -> str:
    """名字的匹配式 (不带命名组): 字间允许一个空格, 两端按文字种类加词边界.

    ``after_kanji=False``: (fork, A-04) 以前的换法 (只给认旧记录用): 短平假名名字不认汉字加单字助词后的位置, 也不套这次新加的普通词."""
    body = "[ 　]?".join(re.escape(ch) for ch in squash(term))  # (fork) 名字表里带空格的, 正文连写也认
    head, tail = _guard(term[0]), _guard(term[-1])
    if head is None and re.fullmatch(f"[{_HIRA}ー]+", term):
        # 短的纯平假名名字前面不能紧挨平假名 (うっか「りさ」ん), 紧挨助词类的字、汉字后的单字助词 (「名前はゆり」)、或后面就是称呼的除外 (「小さい|つな|ちゃん」); 长的只排除落在普通词里的.
        short = len(term) <= _SHORT_HIRAGANA or term in FUNCTION_WORDS
        # 「や」「へ」不在内: 那两个位置上全是「艶やかな」「へようこそ」之类; 与虚词同形的名 (「接客はかなり」) 也不认这个位置
        glued = "(?<=[一-鿿々][をはがでも])|" if after_kanji and term not in FUNCTION_WORDS else ""
        starts = f"(?:(?<![{_HIRA}])|(?<=[{_PARTICLE_BEFORE}])|{glued}(?={body}(?:{HONORIFICS})))"
        prefix = (starts if short else "") + ordinary_word_guard(term, added=after_kanji)
        if len(term) <= _SHORT_HIRAGANA:
            return f"{prefix}{body}(?={NAME_TAIL})"  # (fork)
    else:
        prefix = f"(?<![{head}])" if head else ""
    return prefix + body + (f"(?![{tail}])" if tail else "")


@lru_cache(maxsize=8192)
def compiled_term(term: str) -> re.Pattern[str]:
    """``term_pattern`` 编译后的正则 (缓存; 全库几千个名字不能每次现编)."""
    return re.compile(term_pattern(term))


def starts_a_word(term: str, text: str) -> bool:
    """(fork) 名字在 ``text`` 里有没有一处前面是词界或助词. 不限本片演员的全库匹配用: 那里「はるか」多半是「はるかに」."""
    return re.search(rf"(?:(?<![{_HIRA}])|(?<=[{_PARTICLE_BEFORE}])){re.escape(term)}", text) is not None


def squash(text: str) -> str:
    """去掉空格, 用来做名字的子串预筛 (名字字间可能带一个空格)."""
    return re.sub(r"[ 　]", "", text)


class SentText(str):
    """(fork, Q570) 换过占位符、送翻译的文本. 带着原文: 译文缓存按原文做键, 术语表加减名字不让旧译文失效."""

    __slots__ = ("guard", "original")

    original: str
    guard: GuardedText

    def strip(self, chars: str | None = None) -> SentText:
        out = SentText(super().strip(chars))
        out.original, out.guard = self.original.strip(chars), self.guard
        return out


@dataclass(frozen=True)
class GuardedText:
    """``protect`` 的结果: ``text`` 是送翻译的文本, ``terms[i]`` 对应占位符 ``T{i+1}`` (原文写法)."""

    text: str
    terms: tuple[str, ...] = ()
    optional: frozenset[int] = frozenset()
    """``terms`` 里允许译文省略的下标: 别名 (模型常把括号里的读音别名并掉, 不算改名), 与原文里只作为括号注释出现的名字 (``_annotates``)."""
    checks: tuple[str, ...] = ()
    """没有做替换时, 译后仍要原样出现的必需名字 (原文写法)."""

    def missing(self, translated: str) -> list[str]:
        """必需名字 (原文写法) 里没有原样出现在译文中的. 占位符丢了但模型直接写出了原名, 算通过.
        (fork) 译文里没还原的占位符残片 (「T1形」、单独的「⟧」) 也列在内: 名字别处出现过也不算保住."""
        required = [t for i, t in enumerate(self.terms) if i not in self.optional]
        # (fork) 比对忽略空格差异 (全角 / 半角 / 有无): 模型常把「涼森 れむ」写成「涼森れむ」, 名字本身没丢.
        squashed = squash(translated)
        lost = [t for t in (*required, *self.checks) if t not in translated and squash(t) not in squashed]
        return [*lost, *self._fragments(translated)]

    def _fragments(self, translated: str) -> list[str]:
        """译文里的占位符残片. 没换过占位符时没有; 原文自己写着的「T1」与超出本次编号的不算."""
        if not self.terms:
            return []
        source = _CANONICAL.sub("", self.text)
        return [
            m.group(0)
            for m in _FRAGMENT.finditer(translated)
            if m.group(1) is None
            or (1 <= int(unicodedata.normalize("NFKC", m.group(1))) <= len(self.terms) and m.group(0) not in source)
        ]

    def restore_whole(self, translated: str) -> str | None:
        """(fork, Q570) ``restore``, 还原后还夹着占位符残片的也算还原不了: 这种译文不能按原文存."""
        plain = self.restore(translated)
        return None if plain is None or self._fragments(plain) else plain

    def placeholderize(self, text: str) -> str:
        """``restore`` 的逆操作: 把已还原人名的译文里的名字换回占位符 (长名优先, 同一写法同号), 供按送翻译的写法存译文.
        没有占位符的原文 (``terms`` 为空) 原样返回."""
        if not self.terms:
            return text
        order = sorted(range(len(self.terms)), key=lambda i: (-len(self.terms[i]), i))
        pattern = re.compile("|".join(f"(?P<g{i}>{term_pattern(self.terms[i])})" for i in order))
        return pattern.sub(lambda m: f"{_OPEN}T{int(str(m.lastgroup)[1:]) + 1}{_CLOSE}", text)

    def restore(self, translated: str) -> str | None:
        """把译文里的占位符还原成原名. 出现本次范围外的标准写法占位符时返回 ``None``; 括号 / 全角等写法偏差
        只认本次范围内的编号. 必需名字是否保住由 ``missing`` 判断."""
        if not self.terms:
            return translated
        bad = False

        def repl(match: re.Match[str]) -> str:
            nonlocal bad
            index = int(unicodedata.normalize("NFKC", match.group(2)))
            canonical = match.group(1) == _OPEN and match.group(3) == _CLOSE and match.group(2).isascii()
            if 1 <= index <= len(self.terms):
                return self.terms[index - 1]
            bad = bad or canonical
            return match.group(0)

        restored = _VARIANT.sub(repl, translated)
        return None if bad else restored


def _annotates(text: str, start: int, end: int) -> bool:
    """(fork) 原文这一处名字是不是紧跟在别的名字后面的括号注释 (「角色名(演员名)」). 模型译这种写法几乎总把括号整个省掉, 剧情没有少."""
    return (
        start >= 2
        and text[start - 1] in "(（"
        and text[end : end + 1] in (")", "）")
        and not re.match(r"[\s\W]", text[start - 2])
    )


def protect(
    text: str,
    terms: Iterable[str],
    optional: Iterable[str] = (),
    *,
    substitute: bool = True,
    droppable: Iterable[str] = (),
    after_kanji: bool = True,
) -> GuardedText:
    """把 ``terms`` (必需保留) 与 ``optional`` (别名, 可被译文省略) 里出现在 ``text`` 的名字换成占位符.

    同一写法同号; 必需名字被包在更长的可省略名字里时, 那个长名按必需处理; 每一处都只是括号注释的名字按可省略处理.
    ``droppable`` 里的写法 (开头的名字读音) 即使含着必需名字, 仍可省略.
    ``substitute=False`` 或原文自带 ``⟦⟧`` 时不替换, 只把原文里出现的必需名字写进 ``checks`` 供译后核对.
    """
    required_set = {t.strip() for t in terms if t and t.strip()}
    optional_set = {t.strip() for t in optional if t and t.strip()} - required_set
    names = sorted(required_set | optional_set, key=lambda t: (-len(t), t))
    if not names:
        return GuardedText(text)
    pattern = re.compile("|".join(f"(?P<g{i}>{term_pattern(t, after_kanji)})" for i, t in enumerate(names)))
    if not substitute or _OPEN in text or _CLOSE in text:
        found = {
            m.group(0)
            for m in pattern.finditer(text)
            if names[int(str(m.lastgroup)[1:])] in required_set and not _annotates(text, m.start(), m.end())
        }
        return GuardedText(text, checks=tuple(sorted(found, key=text.index)))
    order: dict[str, int] = {}
    is_optional: dict[str, bool] = {}
    in_story: set[str] = set()

    def repl(match: re.Match[str]) -> str:
        surface = match.group(0)
        base = names[int(str(match.lastgroup)[1:])]
        index = order.setdefault(surface, len(order) + 1)
        is_optional[surface] = base not in required_set
        if not _annotates(text, match.start(), match.end()):
            in_story.add(surface)
        return f"{_OPEN}T{index}{_CLOSE}"

    guarded = pattern.sub(repl, text)
    if not order:
        return GuardedText(text)
    surfaces = tuple(sorted(order, key=order.__getitem__))
    squashed = [squash(t) for t in required_set]
    kept_optional = {squash(t) for t in droppable}
    for surface in surfaces:
        # 必需名字落在更长的可省略名字里 (被它吞掉): 长名一并按必需处理, 两条路径的判法一致.
        if (
            is_optional[surface]
            and squash(surface) not in kept_optional
            and any(r and r in squash(surface) for r in squashed)
        ):
            is_optional[surface] = False
        if surface not in in_story:
            is_optional[surface] = True
    sent = SentText(guarded)
    sent.original = text
    sent.guard = GuardedText(sent, surfaces, frozenset(i for i, n in enumerate(surfaces) if is_optional[n]))
    return sent.guard


_MAX_TERM_SUBSETS = 10
"""(fork) 原文里出现的术语多于这么多个时不再逐个组合 (组合数翻倍增长; 简介里通常 1～5 个)."""


def fewer_term_guards(text: str, required: Sequence[str], aliases: Sequence[str]) -> Iterator[GuardedText]:
    """(fork, A-04) 这份原文按更少的术语换占位符的各种写法 (术语表后来才加了名字时, 旧记录、旧缓存的键);
    每种另给一份以前的匹配法 (``term_pattern`` 的 ``after_kanji=False``) 换出来的."""
    squashed = squash(text)  # 原文写「姓 名」、名单里不带空格的也算写到了
    names = [n for n in dict.fromkeys([*required, *aliases]) if squash(n) in squashed]
    if len(names) > _MAX_TERM_SUBSETS:
        names = []
    for size in range(len(names), -1, -1):
        for subset in map(set, combinations(names, size)):
            wanted, optional = [n for n in required if n in subset], [n for n in aliases if n in subset]
            guarded = protect(text, wanted, optional)
            yield guarded
            if (old := protect(text, wanted, optional, after_kanji=False)).text != guarded.text:
                yield old
