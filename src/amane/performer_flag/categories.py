"""类别映射: 来源上的原文类目 / 词 -> ``PerformerCategory``, 以及一个演员几个来源给出类别时的取舍.

映射表只在这里: 来源原文随判定一起存 (``CategoryBasis.text``), 以后改映射只改本文件再重算.
取舍顺序 (用户 2026-12-13 定): NHpedia 演员页首段定义句 > av-somurie 该演员文章所属顶层分类的多数 (「女装・男の娘」
再看标题里 男の娘 / 女装子 哪个多) > DMM 类目 (只到「男の娘 / 女装子 之一」). 几个来源互相矛盾时都列出并标「来源不一致」.
"""

from __future__ import annotations

import re
from collections import Counter
from collections.abc import Iterable, Sequence
from dataclasses import dataclass

from .kinds import CROSSDRESS_FAMILY, CategoryBasis, PerformerCategory

DMM_CATEGORIES: dict[str, PerformerCategory] = {
    "ニューハーフ": PerformerCategory.NEWHALF,
    "女装・男の娘": PerformerCategory.CROSSDRESS_ANY,
    "アナルセックス（男の娘）": PerformerCategory.CROSSDRESS_ANY,
}
"""DMM / r18dev 类目 (日文名) -> 类别; 键是比较用的原文."""
R18_CATEGORY_IDS: dict[int, PerformerCategory] = {
    4015: PerformerCategory.NEWHALF,
    3036: PerformerCategory.CROSSDRESS_ANY,
    309021: PerformerCategory.CROSSDRESS_ANY,
}
"""r18dev ``derived_category.id`` -> 类别 (同上三个类目)."""
SOM_TOP_CATEGORIES: dict[str, PerformerCategory] = {
    "ニューハーフ": PerformerCategory.NEWHALF,
    "女装・男の娘": PerformerCategory.CROSSDRESS_ANY,
}
"""av-somurie 的顶层分类名 -> 类别."""

_WORDS: tuple[tuple[str, PerformerCategory], ...] = (
    ("ニューハーフ", PerformerCategory.NEWHALF),
    ("男の娘", PerformerCategory.OTOKONOKO),
    ("男の子", PerformerCategory.OTOKONOKO),
    ("女装子", PerformerCategory.CROSSDRESSER),
    ("女装", PerformerCategory.CROSSDRESSER),
)
_WORD_RE = re.compile("|".join(re.escape(word) for word, _ in _WORDS))
_WORD_CATEGORY: dict[str, PerformerCategory] = dict(_WORDS)
_DEFINITION_END = re.compile(r"[。\n]")


def dmm_categories(names: Iterable[str]) -> list[CategoryBasis]:
    """影片 / 作品的 DMM 类目名里命中的类目 (每个命中一条依据, 保序去重)."""
    out: dict[str, CategoryBasis] = {}
    for name in names:
        category = DMM_CATEGORIES.get(name.strip())
        if category is not None and name.strip() not in out:
            out[name.strip()] = CategoryBasis("dmm", name.strip(), category)
    return list(out.values())


def words_in(text: str) -> list[PerformerCategory]:
    """文本里出现的类别词 (按出现次序, 每个类别一次); ``女装子`` 先于 ``女装`` 匹配, 不重复计."""
    found: dict[PerformerCategory, None] = {}
    for match in _WORD_RE.finditer(text):
        found[_WORD_CATEGORY[match.group(0)]] = None
    return list(found)


def word_counts(texts: Iterable[str]) -> Counter[PerformerCategory]:
    """各类别词在文本里出现的篇数 (一篇里同一类只算一次)."""
    counts: Counter[PerformerCategory] = Counter()
    for text in texts:
        counts.update(words_in(text))
    return counts


def definition_sentence(text: str) -> str:
    """NHpedia 演员页首段: 到第一个句号为止的那句定义 (「…は、日本のニューハーフのAV女優。」)."""
    head = text.strip()
    match = _DEFINITION_END.search(head)
    return head[: match.end()].strip() if match else head


def nhpedia_categories(definition: str) -> list[CategoryBasis]:
    sentence = definition_sentence(definition)
    return [CategoryBasis("nhpedia", sentence, category) for category in words_in(sentence)]


def somurie_categories(
    nh_posts: int, crossdress_posts: int, otokonoko_titles: int, crossdresser_titles: int
) -> list[CategoryBasis]:
    """av-somurie 一个演员名下的文章: 顶层分类哪个多; 女装类再看标题词哪个多 (相等或都没有只到「之一」)."""
    if nh_posts == 0 and crossdress_posts == 0:
        return []
    stats = f"ニューハーフ{nh_posts}篇/女装・男の娘{crossdress_posts}篇"
    if nh_posts > crossdress_posts:
        return [CategoryBasis("av_somurie", stats, PerformerCategory.NEWHALF)]
    if crossdress_posts > nh_posts:
        titles = f"{stats}; 標題 男の娘{otokonoko_titles}/女装子{crossdresser_titles}"
        if otokonoko_titles > crossdresser_titles:
            return [CategoryBasis("av_somurie", titles, PerformerCategory.OTOKONOKO)]
        if crossdresser_titles > otokonoko_titles:
            return [CategoryBasis("av_somurie", titles, PerformerCategory.CROSSDRESSER)]
        return [CategoryBasis("av_somurie", titles, PerformerCategory.CROSSDRESS_ANY)]
    # 两个顶层分类篇数相同: 无法取舍, 两类都列 (判定时会标来源不一致以外的「同源并列」).
    return [
        CategoryBasis("av_somurie", stats, PerformerCategory.NEWHALF),
        CategoryBasis("av_somurie", stats, PerformerCategory.CROSSDRESS_ANY),
    ]


def _compatible(left: set[PerformerCategory], right: set[PerformerCategory]) -> bool:
    if left & right:
        return True
    if PerformerCategory.CROSSDRESS_ANY in left and right <= CROSSDRESS_FAMILY:
        return True
    return PerformerCategory.CROSSDRESS_ANY in right and left <= CROSSDRESS_FAMILY


@dataclass(frozen=True)
class ResolvedCategories:
    categories: tuple[PerformerCategory, ...]
    conflict: bool
    bases: tuple[CategoryBasis, ...]


def resolve(bases: Sequence[CategoryBasis]) -> ResolvedCategories:
    """一个对象的各来源类别依据 -> 最终类别. 按来源优先级取第一个有依据的来源; 别的来源与它矛盾时并列全部并标不一致."""
    by_source: dict[str, set[PerformerCategory]] = {}
    for basis in bases:
        by_source.setdefault(basis.source, set()).add(basis.category)
    if not by_source:
        return ResolvedCategories((PerformerCategory.UNKNOWN,), False, ())
    chosen: set[PerformerCategory] | None = None
    conflict = False
    for source in ("nhpedia", "av_somurie", "dmm"):
        current = by_source.get(source)
        if current is None:
            continue
        if chosen is None:
            chosen = set(current)
        elif not _compatible(chosen, current):
            conflict = True
    for source, current in by_source.items():
        if source not in ("nhpedia", "av_somurie", "dmm") and chosen is not None and not _compatible(chosen, current):
            conflict = True
    if conflict:
        merged = set().union(*by_source.values())
        return ResolvedCategories(_ordered(merged), True, tuple(bases))
    final = chosen if chosen is not None else set().union(*by_source.values())
    return ResolvedCategories(_ordered(final), False, tuple(bases))


def _ordered(categories: Iterable[PerformerCategory]) -> tuple[PerformerCategory, ...]:
    wanted = set(categories)
    return tuple(c for c in PerformerCategory if c in wanted)


def merge(*groups: Iterable[PerformerCategory]) -> tuple[PerformerCategory, ...]:
    """多个类别集合并集 (影片类别 = 片自身 DMM 类目 ∪ 片中被标记演员的类别). 已有具体女装类时去掉「之一」, 有具体类别时去掉「未知」."""
    union = {c for group in groups for c in group}
    if union & (CROSSDRESS_FAMILY - {PerformerCategory.CROSSDRESS_ANY}):
        union.discard(PerformerCategory.CROSSDRESS_ANY)
    if len(union) > 1:
        union.discard(PerformerCategory.UNKNOWN)
    return _ordered(union) or (PerformerCategory.UNKNOWN,)
