"""本地系列与 DMM 系列清单的关联口径 (fork): 名字对得上才算同一个系列.

联动作品的系列名取自别的站 (如 deeps 官网的「MM便」), DMM 却把它登记在另一个系列名下; 只凭那一部片的 DMM 系列编号关联,
会把两个不同的系列并成一条. 判定只看名字, 不看片数, 因此对全库通用.
"""

import unicodedata
from collections.abc import Iterable
from difflib import SequenceMatcher
from typing import Final

_RELATED_RATIO: Final = 0.6
"""规范化后的名字相似度达到它算同一系列的不同写法 (如 ``デカ尻CA…`` 与 ``デカ尻人妻…``)."""
_MIN_CONTAINED: Final = 3
"""一个名字包含在另一个里 (``BDSM`` 与 ``BDSM 緊縛…``) 算相关, 被包含的至少要有这么多字."""


def normalize_series_name(name: str) -> str:
    """NFKC, 去掉空白、标点与符号, 英文不分大小写."""
    text = unicodedata.normalize("NFKC", name).casefold()
    return "".join(ch for ch in text if unicodedata.category(ch)[0] not in "ZPSC")


def names_related(a: str, b: str) -> bool:
    """两个系列名是不是同一个系列的写法: 规范化后相同、一个包含另一个、或足够相似."""
    left, right = normalize_series_name(a), normalize_series_name(b)
    if not left or not right:
        return False
    if left == right:
        return True
    short, long = sorted((left, right), key=len)
    if len(short) >= _MIN_CONTAINED and short in long:
        return True
    return SequenceMatcher(None, left, right).ratio() >= _RELATED_RATIO


def is_foreign_link(name: str, catalog_name: str, sibling_names: Iterable[str]) -> bool:
    """本地系列 ``name`` 挂在名为 ``catalog_name`` 的清单上是否是联动作品造成的错挂.

    同时满足才算: 名字与清单名对不上; 与同一清单上的其它本地系列也对不上; 其它本地系列里有名字对得上清单的 (清单有自己的系列).
    """
    if names_related(name, catalog_name):
        return False
    siblings = list(sibling_names)
    if any(names_related(name, other) for other in siblings):
        return False
    return any(names_related(other, catalog_name) for other in siblings)
