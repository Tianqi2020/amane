"""(fork) 名字够不够当同一人的证据: 只有名没有姓的短假名、太短或不含汉字假名的名字同名的人多.

查重 (``actor_dup``)、站点结果的身份核对 (``actor_identity``) 与改名合并共用这一处判定."""

import re
import unicodedata

from ..utils.name_key import has_han_or_kana, match_key

__all__ = [
    "SHORT_KANA_MAX",
    "SHORT_NAME_MIN_KEY",
    "is_generic_name",
    "is_given_only",
    "is_short_kana",
    "is_weak_name",
]

SHORT_NAME_MIN_KEY = 3
"""展示名的比对键至少几个字符才不算「短名」."""

SHORT_KANA_MAX = 3
"""只由这么多个以内的假名组成的名字算「只有名没有姓」的短假名."""


def is_short_kana(name: str) -> bool:
    """名字只由 ``SHORT_KANA_MAX`` 个以内的假名 (含长音符) 组成, 没有汉字 / 字母: 只有名没有姓, 不能当同一人的证据."""
    text = "".join(name.split())
    return 0 < len(text) <= SHORT_KANA_MAX and all(
        "\u3041" <= ch <= "\u3096" or "\u30a1" <= ch <= "\u30fa" or ch == "\u30fc" for ch in text
    )


_ROMAJI_GIVEN = re.compile(r"[A-Za-z\u00c0-\u024f]{1,9}")
"""单独一个词的罗马字; 再长的多半是姓名连写."""


def is_given_only(name: str) -> bool:
    """只有名没有姓: 短假名 (``かおり``), 或它的罗马字写法 (``Kaori``)."""
    return is_short_kana(name) or _ROMAJI_GIVEN.fullmatch(unicodedata.normalize("NFKC", name).strip()) is not None


def is_weak_name(name: str) -> bool:
    """展示名太短或不含汉字假名: 同名的人多, 不能只靠站点 id 判定 (``miru``、``Nia`` 一类)."""
    key = match_key(name)
    return len(key) < SHORT_NAME_MIN_KEY or not has_han_or_kana(name)


def is_generic_name(name: str) -> bool:
    """通用名: 不含汉字假名 (罗马字: 不同汉字的名字罗马字相同)、只有名没有姓的短假名 (``is_short_kana``), 或比对键只有一个字符.
    只凭这个名字对上, 不能替别的名字作证. 两个汉字的名字 (一字姓一字名) 是全名, 不算 (``is_weak_name`` 判站点 id 用, 更严)."""
    return not has_han_or_kana(name) or is_short_kana(name) or len(match_key(name)) < 2
