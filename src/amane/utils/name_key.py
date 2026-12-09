"""分类名的比对键: 判断两个写法是不是同一个名字, 不改写存库的名字.

全半角、大小写、空白、点与引号、连字符与波浪线、各式括号的差异都不算不同; 片假名长音 ``ー`` 保留,
它能区分「ワンズファクトリー」与「ワンズファクトリ」.
"""

import unicodedata

_DELETED = frozenset(
    "・·•‧∙･⋅"  # 中点类
    "'’‘\"“”`´′"  # 引号撇号类
    "."  # 句点
    "-‐‑‒–—―−"  # 连字符 / 破折号类
    "~〜～"  # 波浪线类
)
_BRACKETS: dict[int, str] = {
    **{ord(ch): "(" for ch in "([<{（［＜｛【〈《「『"},
    **{ord(ch): ")" for ch in ")]>}）］＞｝】〉》」』"},
}


def _drop_deleted(text: str) -> str:
    return "".join(ch for ch in text if ch not in _DELETED and not ch.isspace())


def _once(text: str) -> str:
    # 删除两次: NFKC 会把全角 / 半角形式换成上面的字符, 兼容分解也会产生新的空白与标记.
    text = _drop_deleted(unicodedata.normalize("NFKC", _drop_deleted(text))).casefold()
    return text.translate(_BRACKETS)


def match_key(name: str) -> str:
    """NFKC, casefold, 去掉空白 / 中点 / 引号 / 句点 / 连字符 / 波浪线, 各式括号统一成圆括号; 幂等."""
    key = _once(name)
    while (again := _once(key)) != key:
        key = again
    return key
