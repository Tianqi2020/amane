"""分类名的比对键: 判断两个写法是不是同一个名字, 不改写存库的名字.

全半角、大小写、空白、点与引号、顿号逗号斜线、连字符与波浪线、各式括号、不可见字符的差异都不算不同;
汉字只比较简体字形 (``時間`` 与 ``时间`` 同键, 键本身不拿来显示); 片假名长音 ``ー`` 保留,
它能区分「ワンズファクトリー」与「ワンズファクトリ」.
"""

import re
import unicodedata
from collections.abc import Iterable
from functools import lru_cache

from . import zhconv

_DELETED = frozenset(
    "・·•‧∙･⋅"  # 中点类
    "'’‘\"“”`´′"  # 引号撇号类
    "."  # 句点
    "-‐‑‒–—―−─"  # 连字符 / 破折号类 (fork: 含制表横线 U+2500)
    "~〜～"  # 波浪线类
    "、，,､﹐﹑"  # 顿号逗号类
    "/／"  # 斜线
)
_BRACKETS: dict[int, str] = {
    **{ord(ch): "(" for ch in "([<{（［＜｛【〈《「『"},
    **{ord(ch): ")" for ch in ")]>}）］＞｝】〉》」』"},
}


def _invisible(ch: str) -> bool:
    """格式控制字符 (零宽空格、BOM 等, Unicode 类别 Cf) 与变体选择符 (类别 Mn, 肉眼看不出)."""
    return unicodedata.category(ch) == "Cf" or "︀" <= ch <= "️" or "󠄀" <= ch <= "󠇯"


def _drop_deleted(text: str) -> str:
    return "".join(ch for ch in text if ch not in _DELETED and not ch.isspace() and not _invisible(ch))


def strip_unimportant(text: str) -> str:
    """(fork) 去掉不参与比对的字符并统一括号, 不做简体转换."""
    return _drop_deleted(text).translate(_BRACKETS)


def _once(text: str) -> str:
    # 删除两次: NFKC 会把全角 / 半角形式换成上面的字符, 兼容分解也会产生新的空白与标记.
    text = _drop_deleted(unicodedata.normalize("NFKC", _drop_deleted(text))).casefold()
    # 括号先统一: 简体转换会把「」『』换成引号.
    return zhconv.convert(text.translate(_BRACKETS), "zh-cn")


@lru_cache(maxsize=1 << 17)
def match_key(name: str) -> str:
    """NFKC, casefold, 去掉空白 / 中点 / 引号 / 句点 / 顿号逗号 / 斜线 / 连字符 / 波浪线 / 不可见字符, 汉字转简体,
    各式括号统一成圆括号; 幂等. 纯函数, 结果按名字缓存 (标签规整每部片都要对整张类别表重算一遍键)."""
    key = _once(name)
    while (again := _once(key)) != key:
        key = again
    return key


CUSTOM_MARKER = re.compile(r"^\s*[(（]自定义[)）]\s*")
"""旧库文件夹名 / 旧 NFO 里用户手加的「(自定义)」前缀标记; 系列名统一去掉 (用户 2026-12-16 定), 不属于系列名本身."""


def strip_custom_marker(name: str) -> str:
    """去掉开头的「(自定义)」/「（自定义）」标记; 去掉后为空 (名字只有标记) 时原样返回. 幂等."""
    stripped = CUSTOM_MARKER.sub("", name, count=1)
    return stripped if stripped.strip() else name


def has_han_or_kana(name: str) -> bool:
    """名字里有汉字或假名 (含半角片假名). 只含拉丁字母的名字 (如 ``AIKA``/``Aika``) 写法差异可能是不同的人."""
    return any("぀" <= ch <= "ヿ" or "㐀" <= ch <= "鿿" or "豈" <= ch <= "﫿" or "ｦ" <= ch <= "ﾟ" for ch in name)


_PLACEHOLDER_WORDS = frozenset(
    {
        "n/a",
        "na",
        "none",
        "null",
        "unknown",
        "tbd",
        "不明",
        "出所不明",
        "不詳",
        "なし",
        "無し",
        "无",
        "未詳",
        "未知",
        "監督不明",
        "监督不明",
        "名無し",
        "名無",
        "名无",
        "不明監督",
    }
)


_ROLE_PLACEHOLDER = re.compile("(?:監督|监督|導演|导演)?(?:不明|不詳|未詳|なし|無し|名無し)?")
"""去掉空白和符号后只剩「监督 / 导演」字样与「不明 / 不詳 / なし」之类的占位词 (「監督 不明」「----監督」), 不含人名."""


def is_placeholder_name(name: str, *, same_as: Iterable[str | None] = ()) -> bool:
    """站点用来占位的「人名」: 空、纯符号 (``----``)、占位词 (N/A / 不明 / なし),
    或与同片的片商 / 发行商 / 系列同名 (``same_as``, 按比对键比较; 站点把别的字段错填进来). 按模式判断, 不依赖名单里的具体名字."""
    text = name.strip()
    if not text or text.casefold() in _PLACEHOLDER_WORDS:
        return True
    if not any(ch.isalnum() for ch in text):
        return True
    if _ROLE_PLACEHOLDER.fullmatch("".join(ch for ch in text if ch.isalnum())):
        return True
    key = match_key(text)
    return any(other and match_key(other) == key for other in same_as)
