"""日文汉字异体字 / 新旧字体: 只用来换写法再查站点, 不改演员名, 不写别名, 不转成简体中文.

数据: ``_jp_variant_data`` (OpenCC ``JPShinjitaiCharacters.txt``, Apache-2.0, 加少量人名异体字; 生成方法见
``scripts/gen_jp_variants.py``), 再配合 NFKC (相容汉字如 ``﨑`` U+FA11 折成 ``崎``). 例: ``竹內真琴`` 的 ``內`` (U+5167) 各站
都查不到, 标准写法是 ``内`` (U+5185).
"""

from __future__ import annotations

import unicodedata

from ._jp_variant_data import FROM_STANDARD, TO_STANDARD

#: 每个名字最多生成的变体个数 (不含原名), 防止多个异体字组合爆炸; 每个变体都可能多发一次站点请求.
MAX_VARIANTS = 6


def to_standard(name: str) -> str:
    """NFKC 折叠后把异体字 / 旧字体全部换成标准字 (新字体); 站点编码装不下异体字时用."""
    return "".join(TO_STANDARD.get(ch, ch) for ch in unicodedata.normalize("NFKC", name))


def to_old_forms(name: str) -> str:
    """把有旧字体的字全部换成各自第一个异体字 (``沢`` -> ``澤``); 没有的原样."""
    return "".join((FROM_STANDARD[ch][0] if ch in FROM_STANDARD else ch) for ch in name)


def lookup_variants(name: str, *, limit: int = MAX_VARIANTS) -> list[str]:
    """查询用的名字写法: 原名在第一个, 去重; 最多 ``limit`` 个变体.

    顺序: NFKC 折叠 -> 全部换标准字 -> 逐字换成标准字 (只换一处) -> 逐字换成异体字 (只换一处) -> 全部换旧字体.
    逐字替换只在日文常用字形范围内展开, 且有 ``limit`` 上限, 不做全组合.
    """
    out = [name]

    def add(candidate: str) -> None:
        if candidate and candidate not in out and len(out) <= limit:
            out.append(candidate)

    add(unicodedata.normalize("NFKC", name))
    standard = to_standard(name)
    add(standard)
    for i, ch in enumerate(name):
        if ch in TO_STANDARD:
            add(name[:i] + TO_STANDARD[ch] + name[i + 1 :])
    for i, ch in enumerate(standard):
        for variant in FROM_STANDARD.get(ch, ())[:1]:
            add(standard[:i] + variant + standard[i + 1 :])
    add(to_old_forms(standard))
    return out
