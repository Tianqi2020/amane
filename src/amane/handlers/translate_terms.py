"""翻译前的术语表: 人名 (演员、别名、导演) 做占位符保护与译后校验, 片商 / 系列 / 厂牌名只进提示词参考表.

保护机制见 ``llm/term_guard.py``. 这里决定「哪些名字、按什么口径」.
"""

from __future__ import annotations

import re
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass

from ..aggregate import tunables
from ..llm.plot_words import is_maker_name
from ..llm.term_guard import HONORIFICS, compiled_term, is_katakana_name, squash, starts_a_word
from ..llm.term_keep import is_common_katakana, is_genre_word
from ..llm.translation_check import named_readings, opening_readings
from ..utils.language import has_han

__all__ = [
    "KnownNames",
    "NameIndex",
    "actor_terms",
    "film_terms",
    "given_name_tokens",
    "kanji_given_names",
    "known_names_in",
    "named_in_text",
    "own_given_names",
    "source_credits",
    "split_parenthetical",
    "usable_term",
]

_MIN_GLOBAL_LEN = 3
_MAX_SHORT_KATAKANA = 3
_SHORT_HIRAGANA_NAME = re.compile("[ぁ-ゟ]{3}")
_HAS_KATAKANA = re.compile("[ァ-ヺｦ-ﾟ]")
_PARENTHESES = re.compile(r"[(（][^()（）]*[)）]")
_PAREN = re.compile(r"^(?P<base>[^()（）]+?)\s*[(（](?P<inner>[^()（）]+)[)）]$")


def usable_term(name: str, *, own: bool = False) -> bool:
    """名字能不能当术语: 本人 (展示名) 只要不是单字; 全库口径的名字 (其他演员、别名) 至少 3 字或恰为 2 个汉字,
    且 3 字以内的纯片假名名字不要 (「ニック」会嵌在テクニック里), 常见外来语不要 (资料站会把「アイドル」列成别名).

    过短的假名名字 (如「ひな」「りさ」) 会误伤普通词句里的同形片段, 故不作全库匹配.
    """
    name = name.strip()
    if len(name) < 2:
        return False
    if own:
        return True
    if (len(name) <= _MAX_SHORT_KATAKANA and is_katakana_name(name)) or is_common_katakana(name):
        return False
    return len(name) >= _MIN_GLOBAL_LEN or all(has_han(ch) for ch in name)


_ORDINARY_ALIASES = frozenset({"可愛", "熟女", "人妻", "美女", "素人", "女優"})


def _usable_alias(name: str) -> bool:
    """别名能不能当术语: 资料站会把片商名与普通词列成别名, 保护起来会把「可愛い」拆开."""
    name = name.strip()
    return usable_term(name) and name not in _ORDINARY_ALIASES and not is_maker_name(name)


_CALLED = re.compile(f"(?<=..)(?:{HONORIFICS}|ちゃ)$")  # (fork) 「ちゃ」是资料站截断的称呼
"""带称呼的别名 (「実澪さん」「ひなこちゃん」), 称呼前至少 2 个字."""
_LATIN_NAME = re.compile(r"[A-Z\u00c0-\u00de][A-Za-z\u00c0-\u024f .'-]{2,}")


def _bare_forms(names: Iterable[str]) -> list[str]:
    """(fork) 名字加上去掉称呼后的写法 (资料站把「実澪さん」整个记成别名, 简介里写的是「実澪」)."""
    found: list[str] = []
    for name in (n.strip() for n in names if n and n.strip()):
        found.append(name)
        if (bare := _CALLED.sub("", name)) != name:
            found.append(bare)
    return [*dict.fromkeys(found)]


def _must_keep(name: str, *, hiragana: int | None = None) -> bool:
    """(fork) 本片 / 本人的别名、署名写在原文里时必须原样保留的写法. 范围限于这几个人, 所以比全库匹配的口径宽
    (3 字以内的片假名名「サリー」「マリカ」、罗马字名「Riko」都算); 普通词、片商名、类别词与常见外来语不算."""
    name = name.strip()
    if len(name) < 2 or name in _ORDINARY_ALIASES or is_maker_name(name):
        return False
    if is_genre_word(name) or is_common_katakana(name):
        return False
    if has_han(name) or _HAS_KATAKANA.search(name):
        return True
    if _ALL_HIRAGANA.fullmatch(name):
        return len(name) >= (hiragana or tunables.llm_settings().check_min_hiragana_alias)
    return _LATIN_NAME.fullmatch(name) is not None


_KANJI_NAME = re.compile("[一-鿿々]{3,}")
_KANJI = "一-鿿々㐀-䶿"


def kanji_given_names(names: Iterable[str], text: str, display: Iterable[str] = ()) -> list[str]:
    """(fork) 全汉字姓名单独写出的名 (「東条実澪」的「実澪」): 姓名末尾 2～3 个字, 在原文里两边都不挨别的汉字.
    和名挨着别的汉字的 (「社内一美人」) 认不出是不是名, 不算. 3 个字的姓名只认展示名 ``display``: 别名里的多有「奏自由」这种, 末两个字是普通词."""
    shown = {n.replace(" ", "").replace("　", "") for n in display}
    text = re.sub(f"(?<=[{_KANJI}])[ 　](?=[{_KANJI}])", "", text)  # 「伊藤 菜桜」里的名不算单独写出
    found: list[str] = []
    for full in (n.replace(" ", "").replace("　", "") for n in names if n):
        if not _KANJI_NAME.fullmatch(full):
            continue
        for size in (3, 2):
            tail = full[-size:]
            if (size <= len(full) - 2 or (size < len(full) and full in shown)) and re.search(
                f"(?<![{_KANJI}]){tail}(?![{_KANJI}])", text
            ):  # 别名要姓至少两个字
                found.append(tail)
                break
    return [*dict.fromkeys(found)]


def source_credits(raw: Mapping[str, object] | None, source: str | None) -> list[str]:
    """(fork) 简介来源那一页自己写的出演署名 (``raw`` 里该来源快照的演员名): 署名后来换成了本名的
    (「はるか」), 简介里写的还是署名, 要原样保留."""
    key = str(source or "").split(",")[0]
    if not key or not raw:
        return []
    snapshot = raw.get(key) or raw.get(key.split(":", 1)[0])
    actors = snapshot.get("actors") if isinstance(snapshot, Mapping) else None
    if not isinstance(actors, list):
        return []
    found: list[str] = []
    for actor in actors:
        if not isinstance(actor, Mapping) or actor.get("gender") == "male":
            continue
        name = actor.get("name")
        if isinstance(name, str) and name.strip():
            found.append(split_parenthetical(name)[0])
    return found


def _in_text(name: str, text: str, squashed: str | None = None) -> bool:
    """名字按词边界出现在文本里. 先做去空格的子串预筛, 命中的才跑 (缓存过的) 带边界的正则."""
    if not name or squash(name) not in (squashed if squashed is not None else squash(text)):
        return False
    return compiled_term(name).search(text) is not None


class NameIndex:
    """(fork) 全库名字表预处理一次、反复查: 几万个名字按去空格写法的前两个字分桶, 查一段文字只看文字里出现得了的那些.

    逐个名字过一遍的写法, 全库重判时每段简介都要几万次筛选与子串查找, 事件循环被占住十几分钟."""

    def __init__(self, names: Iterable[str]) -> None:
        self._by_key: dict[str, list[tuple[int, str]]] = {}
        self._sizes: dict[str, set[int]] = {}
        for order, raw in enumerate(names):
            if not usable_term(raw):
                continue
            name = raw.strip()
            key = squash(name)
            self._by_key.setdefault(key, []).append((order, name))
            self._sizes.setdefault(key[:2], set()).add(len(key))

    def found(self, text: str) -> list[str]:
        """按词边界出现在 ``text`` 里的名字, 顺序同建表时."""
        squashed = squash(text)
        keys: set[str] = set()
        for at, first in enumerate(squashed):
            for head in (first, squashed[at : at + 2]):
                for size in self._sizes.get(head, ()):
                    key = squashed[at : at + size]
                    if key in self._by_key:
                        keys.add(key)
        hits = sorted(hit for key in keys for hit in self._by_key[key])
        found = [name for _, name in hits if compiled_term(name).search(text) is not None]
        return [n for n in found if not _SHORT_HIRAGANA_NAME.fullmatch(n) or starts_a_word(n, text)]


@dataclass(frozen=True)
class KnownNames:
    """(fork) ``Repository.list_protected_names()`` 的三组建好索引; 批量处理时建一次、整轮共用."""

    people: NameIndex
    orgs: NameIndex
    aliases: NameIndex

    @classmethod
    def of(cls, known: tuple[Sequence[str], Sequence[str], Sequence[str]]) -> KnownNames:
        people, orgs, aliases = known
        # 别人的 2 字别名多半是普通词的一截, 不要
        long_aliases = (n for n in aliases if _usable_alias(n) and len(n.strip()) > 2)
        return cls(NameIndex(people), NameIndex(orgs), NameIndex(long_aliases))


def known_names_in(text: str, names: Iterable[str] | NameIndex) -> list[str]:
    """``names`` 中按词边界出现在 ``text`` 里、且够长可全库匹配的名字."""
    return (names if isinstance(names, NameIndex) else NameIndex(names)).found(text)


def _opens(name: str, text: str) -> bool:
    """简介是不是以这个名字开头 (「伊藤菜桜（いとう なお）は…」)."""
    text = text.lstrip()
    if squash(name) not in squash(text):  # (fork) 不在文字里的名字不编译正则: 全库重判时编译占大头
        return False
    match = compiled_term(name).match(text)
    return match is not None and text[match.end() :].lstrip().startswith(("（", "(", "は", "、"))


def split_parenthetical(name: str) -> tuple[str, str | None]:
    """``本名（别名）`` 拆成 ``(本名, 别名)``; 没有括号时别名为 ``None``."""
    match = _PAREN.match(name.strip())
    if match is None:
        return name.strip(), None
    return match["base"].strip(), match["inner"].strip()


# (fork, Q139) 简介里靠这类写法引出的名字 (爱称、旧名、粉丝名、艺名), 多半不在演员库里, 模型会改写成汉字
_NAME_WORDS = "愛称|あだ名|ニックネーム|呼び名|呼称|ファンネーム|ファンの(?:名称|総称)|旧芸名|旧名"
_QUOTE_OPEN, _QUOTE_CLOSE = '「『“"', '」』”"'
_KANA_WORD = "[ぁ-ゖァ-ヺー]{3,12}"
_MARKED_NAMES = (
    # 「愛称は「X」」
    re.compile(
        rf"(?:{_NAME_WORDS})\s*(?:は|[:：])?\s*[{_QUOTE_OPEN}]([^{_QUOTE_OPEN}{_QUOTE_CLOSE}。、\n]{{2,12}})[{_QUOTE_CLOSE}]"
    ),
    # 「愛称はX。」: 不带引号的只认整段假名
    re.compile(rf"(?:{_NAME_WORDS})\s*(?:は|[:：])\s*({_KANA_WORD})(?=です|だ。|[。、，,！!）)\n]|$)"),
    # 「「X」の愛称」「「X」名義」
    re.compile(
        rf"[{_QUOTE_OPEN}]([^{_QUOTE_OPEN}{_QUOTE_CLOSE}。、\n]{{2,12}})[{_QUOTE_CLOSE}]\s*(?:の(?:{_NAME_WORDS})|の?名義)"
    ),
    # 「Xの愛称で」: X 前面是句读或主语助词
    re.compile(rf"(?:^|(?<=[。、，,「『（(\n 　は]))({_KANA_WORD})の(?:愛称|ニックネーム)"),
)
_HAS_KANA_CHAR = re.compile("[ぁ-ゖァ-ヺ]")


def _marked_names(text: str) -> list[str]:
    # 「X(本名)」只认 X; 「ノア/Noa」两种写法分开看
    found = (
        part.strip()
        for pattern in _MARKED_NAMES
        for m in pattern.finditer(text)
        for part in re.split("[/／]", _PARENTHESES.sub("", m[1]))
    )
    return [
        n
        for n in dict.fromkeys(found)
        if _HAS_KANA_CHAR.search(n)
        and n not in _ORDINARY_ALIASES
        and not is_genre_word(n)
        and not is_common_katakana(n)
        and not _PARTICLE_INSIDE.search(n)
    ]


_PARTICLE_INSIDE = re.compile("[一-鿿ァ-ヺ][のなをに][一-鿿]|です|ません|ない")
"""引号里是一句话或短语 (「素敵な毎日」) 的不当名字."""


def actor_terms(
    name: str,
    own_aliases: Iterable[str],
    text: str,
    known: KnownNames | tuple[Sequence[str], Sequence[str], Sequence[str]],
) -> tuple[list[str], list[str], list[str]]:
    """演员简介的术语表 ``(必需, 可省略, 片商系列参考表)``; ``known`` = ``Repository.list_protected_names()`` 的三组.

    必需 = 本人展示名 (简介开头写的是别名时, 那个别名也算, 免得主语被译丢; 括号之外写到的汉字 / 片假名别名也算) 与单独写出的名 (不带姓),
    加简介里出现的库内其他演员名; 可省略 = 开头的名字读音、本人别名、其他演员 3 字以上的别名、2 个汉字的其他演员名 (太短可能只是普通词; 译文可以省略, 保留则必须原样); 参考表 = 简介里出现的片商 / 系列 / 厂牌名
    (不做占位符, 只在提示词里要求不要音译成汉字).
    """
    index = known if isinstance(known, KnownNames) else KnownNames.of(known)
    own_aliases = _bare_forms(own_aliases)
    kept = [n for n in own_aliases if _must_keep(n) and not _CALLED.search(n)]  # 带称呼的不作必需
    own_aliases = [n for n in own_aliases if _usable_alias(n)]
    required = [name.strip()] if usable_term(name, own=True) and _in_text(name.strip(), text) else []
    own_names = [name, *own_aliases]
    required += [*given_name_tokens(own_names, text), *own_given_names(own_names, text)]
    required += [n for n in own_aliases if _opens(n, text)]
    # (fork) 正文里 (括号之外) 写到的本人别名, 带汉字或片假名的不能省也不能改写
    outside = _PARENTHESES.sub(" ", text)
    required += [n for n in kept if _in_text(n, outside)]
    required += kanji_given_names(own_names, outside, [name])
    # (fork) 引号或行首写着「名字（读音）」的另一个名字 (旧艺名、别人): 名字要原样保留, 读音可省、保留就要原样
    optional: list[str] = []
    for other in _marked_names(text):  # (fork, Q139)
        if squash(other) not in {squash(n) for n in required}:
            required.append(other)
    for other, reading in named_readings(text):
        if usable_term(other, own=True) and squash(other) not in {squash(n) for n in required}:
            required.append(other)
        optional.append(reading)
    for n in index.people.found(text):
        (optional if len(n) <= 2 else required).append(n)
    optional += [n for n in own_aliases if _in_text(n, text)]
    optional += index.aliases.found(text)
    optional += opening_readings(text)  # (fork) 开头的读音: 可以省掉, 保留就要原样
    required = [*dict.fromkeys(required)]
    return (
        required,
        [*dict.fromkeys(n for n in optional if n not in required)],
        [*dict.fromkeys(index.orgs.found(text))],
    )


_NON_WORD = re.compile(r"[^\u3040-\u30fa\u30fc-\u30ff一-鿿々A-Za-z0-9]")  # (fork) 间隔号「・」是词界
_PARTICLES = (
    "から",
    "まで",
    "より",
    "って",
    "ちゃん",
    "さん",
    "くん",
    "は",
    "が",
    "を",
    "に",
    "の",
    "と",
    "も",
    "へ",
    "で",
    "や",
    "ね",
    "よ",
)
"""名后面常跟的助词 / 称呼 (「はるかは」「さりちゃん」): 平假名名与它们连写成一串, 去掉后才是名."""
_MIN_TOKEN = 2
_MAX_TOKEN = 8


def _script(ch: str) -> str:
    """假名的文字类型: ``h`` 平假名、``k`` 片假名, 长音符随前一个字 (单独时空串); 不是假名为空串."""
    if "ぁ" <= ch <= "ゟ":
        return "h"
    if "ァ" <= ch <= "ヺ":
        return "k"
    return "-" if ch == "ー" else ""


def _kana_runs(text: str) -> list[tuple[int, int, str]]:
    """文本里同一种文字类型的连续假名串 ``(起, 止, 类型)``: 平假名与片假名在交界处切开 (「サリは」是「サリ」+「は」), 长音符跟着前面的串."""
    runs: list[tuple[int, int, str]] = []
    start, kind = -1, ""
    for i, ch in enumerate(text):
        script = _script(ch)
        if script == "-" and kind:
            continue
        if script in ("h", "k") and script == kind:
            continue
        if kind:
            runs.append((start, i, kind))
        start, kind = (i, script) if script in ("h", "k") else (-1, "")
    if kind:
        runs.append((start, len(text), kind))
    return runs


def _boundary(ch: str, kind: str) -> bool:
    """串边上的字算不算词界: 没有字、不是字 (括号、标点)、或另一种假名 (文字类型交界)."""
    return not ch or bool(_NON_WORD.match(ch)) or _script(ch) not in ("", "-", kind)


def given_name_tokens(names: Iterable[str], text: str) -> list[str]:
    """简介里单独写出的名 (不带姓的假名, 如『さり』): 文本里同一种文字类型的假名串 (平假名与片假名交界处切开), 前面是词界 (括号、标点、首尾、
    另一种假名), 后面是词界或常见助词 / 称呼 (「はるかは」「さりちゃん」), 且是本片演员某个写法 (展示名、别名) 的结尾 (比整名短、至少 2 字).
    这样的词是这位演员的名, 译文必须原样保留 (模型会把它意译成汉字); 不是名字的假名词不会是演员写法的结尾.

    平假名串前面也可能连着助词 (「元モデルのひかるの」): 去掉开头一个助词的写法也算候选. (fork) 平假名串紧挨在汉字 (含「々」) 后面
    (「妻のゆう」「父親とれむ」) 时, 只认去掉开头助词以后的写法: 不以助词开头的多是送假名. 几个候选都是某个写法的结尾时, 取在那个写法里
    前面正好是汉字 / 另一种文字的 (「紺野ひかる」的「ひかる」), 胜过只是全假名读音的结尾 (「こんのひかる」的「のひかる」); 都一样时取靠前 (长) 的."""
    pool = [n.strip() for n in names if n and n.strip()]
    found: list[str] = []
    for start, end, kind in _kana_runs(text):
        before = text[start - 1] if start > 0 else ""
        after = text[end] if end < len(text) else ""
        glued = not _boundary(before, kind)
        if glued and not (kind == "h" and (before == "々" or has_han(before))):
            continue
        run = text[start:end]
        ends = [run] if _boundary(after, kind) else []
        if kind == "h":  # 名与助词同是平假名时连成一串: 去掉结尾的助词 / 称呼再看
            ends += [run[: -len(p)] for p in _PARTICLES if run.endswith(p) and len(run) > len(p)]
            headless = [t[1:] for t in ends if len(t) > 1 and t[0] in _LEADING_PARTICLES]
            ends = [t for t in headless if t not in _PLAIN_WORDS] if glued else ends + headless
            # (fork) 「名+称呼+助词」(「りなちゃんに」) 剥掉助词后还带称呼: 再剥一层
            ends += [t[: -len(h)] for t in ends if t != run for h in ("ちゃん", "さん", "くん") if t.endswith(h)]
        best, level = "", 0
        for token in ends:
            if not _MIN_TOKEN <= len(token) <= _MAX_TOKEN or token in found or token in _PARTICLES:
                continue  # 「はちゃんと」去掉首尾剩「ちゃん」, 恰是别名「〇〇ちゃん」的结尾, 不是名
            if kind == "k" and is_genre_word(token):
                continue  # (fork) 别名里混着「個撮…黒ギャル」这样的称呼, 结尾是普通词
            # (fork) 汉字后面认出的名, 换占位符与译后检查的匹配式 (``term_pattern``) 在这一处也要认, 否则是「认作必需却不换、
            # 不查」(「はかなり」「艶や…」这类两可的位置); 紧挨汉字时名从去掉开头助词处起
            if glued and compiled_term(token).match(text, start + 1) is None:
                continue
            score = _tail_score(pool, token, kind)
            if score > level:
                best, level = token, score
        if best:
            found.append(best)
    return found


_LEADING_PARTICLES = frozenset("のはがをにともへでや")
"""平假名串开头可能连着的单字助词 (「…のひかる」)."""
_PLAIN_WORDS = frozenset({"こと", "もの", "とき", "ため", "よう", "まま", "ほう", "ところ"})
"""(fork) 「様のことが」这类形式名词: 紧挨汉字的串去掉助词后是它们时不当名 (别名「ことこと」的结尾撞上「こと」)."""


def _tail_score(pool: Sequence[str], token: str, kind: str) -> int:
    """``token`` 是不是某个演员写法的结尾 (比整名短): 2 = 在那个写法里前面是汉字 / 另一种文字 (名的完整写法); 1 = 只是全假名写法的尾巴;
    0 = 不是, 或把一个名从中间切开了 (「武田エレナ」「エレナ」的「レナ」: 前面还剩汉字, 或只剩一个字)."""
    score = 0
    for name in pool:
        if name == token or not name.endswith(token):
            continue
        rest = name[: -len(token)]
        if _script(rest[-1]) not in (kind, "-"):
            return 2
        if len(rest) > 1 and all(_script(ch) in (kind, "-") for ch in rest):
            score = 1
    return score


_KANA_GIVEN_NAME = re.compile(r"(?<=[^ぁ-ゟー 　])[ 　]?([ぁ-ゟ][ぁ-ゟー]{2,}?)(?:ちゃん|さん|くん)?$")
_HONORIFIC = re.compile(f"(?<=[ぁ-ゟー]{{2}})(?:{HONORIFICS})")
_ALL_HIRAGANA = re.compile(r"[ぁ-ゟー 　]+")
_NOT_A_HEAD = frozenset("ぁぃぅぇぉっゃゅょゎー")
"""名不会以小写假名或长音开头."""


def own_given_names(names: Iterable[str], text: str) -> list[str]:
    """(fork) 本片演员 3 字以上的平假名名, 前后连着别的平假名也认 (「優しいひまりからは」「系のまいこちゃん」; ``given_name_tokens`` 只看整串, 这些会漏).

    两种依据: 某个写法里汉字或片假名后面的整段平假名 (「木下ひまり」); 或后面跟着称呼, 且是某个写法的结尾 (``_called_name``).
    撞上普通词的一截 (「しがみつき」) 由 ``term_guard.term_pattern`` 排除. 只跟着姓出现的不算: 整名自己会保护."""
    pool = [n.strip() for n in names if n and n.strip()]
    called = [_called_name(pool, text, m.start()) for m in _HONORIFIC.finditer(text)]
    given = [m[1] for n in pool if (m := _KANA_GIVEN_NAME.search(n)) and m[1] not in _PARTICLES]
    for full in sorted({n for n in pool if not _ALL_HIRAGANA.fullmatch(n)}, key=len, reverse=True):
        if squash(full) in squash(text):
            text = compiled_term(full).sub("\n", text)
    return [*dict.fromkeys(n for n in (*(n for n in given if _in_text(n, text)), *called) if n)]


def _called_name(pool: Sequence[str], text: str, end: int) -> str:
    """称呼 (从 ``end`` 开始) 前面的名; 认不出为空串. 依据最足的优先; 只有全平假名读音可依时名从哪里开始并不确定,
    取 3 字以上里最短的 (「そんなきらりちゃん」对「あいなきらり」是「きらり」), 汉字后面的「い」「の」当作送假名与助词; 称呼前面写的就是整个读音时不取它的尾巴."""
    best, level = "", 0
    for size in range(_MIN_TOKEN, min(_MAX_TOKEN, end) + 1):
        token = text[end - size : end]
        if any(_script(ch) not in ("h", "-") for ch in token):
            break
        if token[0] in _NOT_A_HEAD:
            continue
        score = _tail_score(pool, token, "h")
        if score == 1 and (size == _MIN_TOKEN or (token[0] in "いの" and has_han(text[end - size - 1 : end - size]))):
            continue
        if score > level:
            best, level = token, score
    if level == 1 and any(len(n) > len(best) and _ALL_HIRAGANA.fullmatch(n) and text.endswith(n, 0, end) for n in pool):
        return ""
    return best


def named_in_text(candidates: Sequence[Sequence[str]], text: str) -> int | None:
    """(fork) 几位演员共用一个署名 (「Alice」) 时, 简介写的是哪一位: 返回唯一对得上的那位在 ``candidates`` 里的下标, 没有或不止一位为 ``None``.

    每位给出 ``[展示名, *别名]``. 只看她自己独有的写法, 共用的说明不了是谁. 整名优先: 一位的整名「鈴木ありす」里可能嵌着另一位的名「ありす」,
    谁的整名都没写时才看单独写出的名."""
    whole: list[int] = []
    given: list[int] = []
    for i, names in enumerate(candidates):
        shared = {n for j, others in enumerate(candidates) if j != i for n in others}
        own = [n for n in names if n not in shared]
        if any(_in_text(n, text) for n in own if (usable_term(n, own=True) if n == names[0] else _usable_alias(n))):
            whole.append(i)
        elif given_name_tokens(own, text) or own_given_names(own, text):
            given.append(i)
    found = whole or given
    return found[0] if len(found) == 1 else None


def film_terms(
    actors: Iterable[str],
    directors: Iterable[str],
    aliases: Iterable[str],
    orgs: Iterable[str],
    text: str,
    renamed: Iterable[str] = (),
    signed: Iterable[str] = (),
) -> tuple[list[str], list[str], list[str]]:
    """影片简介的术语表 ``(必需, 可省略, 参考表)``: 必需 = 该片演员与导演 (带括号的拆开, 括号里的写法算别名), 加 ``renamed``
    (署名是旧艺名的演员现在的展示名) 里简介写着的, 加这些演员在括号之外写到的别名 (含去掉称呼的写法)、单独写出的名, 与
    ``signed`` (简介来源页的出演署名, ``source_credits``) 里写着的; 可省略 = 这些演员在库里的别名 (全库口径, 过短的不要); 参考表 = 简介里出现的片商 / 发行商 / 系列名."""
    actors = list(actors)
    aliases = _bare_forms(aliases)
    required: list[str] = []
    optional: list[str] = []
    # 本片演员的名 (不带姓) 单独出现在简介里时当必需名字: 展示名与别名都当来源, 别名只在这里按「本片演员的」口径用, 不进全库匹配.
    own_names = [split_parenthetical(a)[0] for a in actors] + aliases
    required += [*given_name_tokens(own_names, text), *own_given_names(own_names, text)]
    for raw in (*actors, *directors):
        base, inner = split_parenthetical(raw)
        if usable_term(base, own=True) and not is_maker_name(base):  # 来源会把片商名填进导演栏
            required.append(base)
        if inner and usable_term(inner):
            optional.append(inner)
    required += [n for n in renamed if usable_term(n, own=True) and _in_text(n, text)]
    outside = _PARENTHESES.sub(" ", text)
    required += [n for n in aliases if _must_keep(n) and not _CALLED.search(n) and _in_text(n, outside)]
    required += [
        n
        for n in signed
        if _must_keep(n, hiragana=max(2, tunables.llm_settings().check_min_hiragana_alias - 1)) and _in_text(n, outside)
    ]
    required += kanji_given_names(own_names, outside, [split_parenthetical(a)[0] for a in actors])
    optional += [a.strip() for a in aliases if _usable_alias(a)]
    required = [*dict.fromkeys(required)]
    glossary = [o.strip() for o in dict.fromkeys(orgs) if o and o.strip() and _in_text(o.strip(), text)]
    return required, [*dict.fromkeys(n for n in optional if n not in required)], glossary
