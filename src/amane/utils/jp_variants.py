"""日文汉字异体字 / 新旧字体: 只用来换写法再查站点, 不改演员名, 不写别名, 不转成简体中文.

数据: ``_jp_variant_data`` (OpenCC ``JPShinjitaiCharacters.txt``, Apache-2.0, 加少量人名异体字; 版本与生成方法见
``scripts/gen_jp_variants.py``), 再配合 NFKC (相容汉字如 ``﨑`` U+FA11 折成 ``崎``). 例: ``竹內真琴`` 的 ``內`` (U+5167) 各站
都查不到, 标准写法是 ``内`` (U+5185).

方向: 默认只做「异体字 / 旧字体 -> 标准字 (新字体)」, 站点收录的几乎都是标准字. 反方向 (标准字 -> 旧字体) 只对
``_TO_OLD`` 这张小白名单展开: 都是人名里真有人在用的旧字体 (戸籍法施行規則別表第二「正字」与常见人名异体字),
不用 OpenCC 全表反向展开 (那会把「国」「条」之类的普通字都换一遍, 请求数成倍增加).

请求数上限: 每个名字最多 ``MAX_VARIANTS`` 个变体, 每个演员 (展示名 + 别名) 合计最多 ``MAX_VARIANTS_PER_ACTOR`` 个
(``db/actor_lookup.py``); 站点再按实际请求的地址 / 检索词去重 (``handlers/actor_scrape.py``).
"""

from __future__ import annotations

import unicodedata

from ._jp_variant_data import TO_STANDARD

#: 每个名字最多生成的变体个数 (不含原名).
MAX_VARIANTS = 3
#: 每个演员 (展示名 + 全部别名) 合计最多的变体个数 (不含真名).
MAX_VARIANTS_PER_ACTOR = 4

#: 标准字 -> 人名里仍有人使用的旧字体 / 异体字 (每个标准字最多两种); 依据: 戸籍法施行規則別表第二 (正字) 与
#: 人名用漢字表里常见的异体字; 与 OpenCC 数据交叉核对过, 每一项都在 ``TO_STANDARD`` 里有反向条目.
_TO_OLD: dict[str, tuple[str, ...]] = {
    "高": ("髙",),
    "崎": ("﨑", "嵜"),
    "沢": ("澤",),
    "辺": ("邊", "邉"),
    "斎": ("齋",),
    "斉": ("齊",),
    "島": ("嶋", "嶌"),
    "真": ("眞",),
    "浜": ("濱",),
    "徳": ("德",),
    "国": ("國",),
    "条": ("條",),
    "内": ("內",),
    "桜": ("櫻",),
    "恵": ("惠",),
    "広": ("廣",),
    "関": ("關",),
    "竜": ("龍",),
    "滝": ("瀧",),
}


def to_standard(name: str) -> str:
    """NFKC 折叠后把异体字 / 旧字体全部换成标准字 (新字体); 站点编码装不下异体字时用."""
    return "".join(TO_STANDARD.get(ch, ch) for ch in unicodedata.normalize("NFKC", name))


def lookup_variants(name: str, *, limit: int = MAX_VARIANTS) -> list[str]:
    """查询用的名字写法: 原名在第一个, 去重; 最多 ``limit`` 个变体.

    顺序: NFKC 折叠 -> 全部换标准字 -> 逐字换标准字 (只换一处, 名字里有多个异体字时) -> 标准字形上白名单旧字体逐字换 (只换一处).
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
        for old in _TO_OLD.get(ch, ()):
            add(standard[:i] + old + standard[i + 1 :])
    return out
