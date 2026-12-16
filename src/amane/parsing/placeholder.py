"""来源给的「没有 / 保密」占位值: 演员名、导演、系列、标签等字段共用的判定.

来源把「没有演员」「名字不公开」写成一个占位符 (``-``、``---``、``＊＊＊``、wiki 的空链接 ``[[]]``、``不明`` ...),
照原样入库会被建成实体. 这里是公共判定, 在 ``MediaMetadata`` 构造时统一过滤 (``crawlers/models.py``),
各站解析器不必各写一遍; 旧快照重新合并时同样经过它.

规则 (``is_placeholder``):

- 去掉空白后为空;
- 没有任何字母或数字 (全是标点 / 符号 / 括号 / 空白, 如 ``-`` ``＊＊＊`` ``[[]]`` ``???``);
- 折叠 (NFKC + 小写 + 去空白) 后落在 ``PLACEHOLDER_WORDS`` 里.

不判单个字符: 单字艺名 (``杏`` ``葵``) 是真人. 带占位字符的真名 (``@LISA``) 含字母, 不受影响.
"""

import re
import unicodedata

#: 明确的占位词 (折叠后比较: NFKC、小写、去掉空白). 标点占位由「没有字母数字」一条覆盖, 不必列.
PLACEHOLDER_WORDS: frozenset[str] = frozenset(
    {
        "不明",
        "不詳",
        "不详",
        "未定",
        "未知",
        "未公開",
        "未公开",
        "非公開",
        "非公开",
        "非公表",
        "素人",
        "名無し",
        "名無しさん",
        "匿名",
        "出演者不明",
        "女優不明",
        "女優名不明",
        "出演者未定",
        "unknown",
        "n/a",
        "anonymous",
        "none",
        "null",
    }
)


def _fold(value: str) -> str:
    return "".join(unicodedata.normalize("NFKC", value).casefold().split())


def is_placeholder(value: str | None) -> bool:
    """这个值是不是来源的占位符 (空、纯符号、占位词); 真实的单字名不算."""
    if value is None:
        return True
    folded = _fold(value)
    if not any(ch.isalnum() for ch in folded):
        return True
    return folded in PLACEHOLDER_WORDS


#: 非演员字段 (导演 / 系列 / 片商 / 发行商) 也套用占位词表, 但「素人」在这些字段里是真实取值 (系列、厂牌名), 不算占位.
_LABEL_FIELD_WORDS = PLACEHOLDER_WORDS - {"素人"}
_SINGLE_LATIN = re.compile(r"[A-Za-z]")
#: 单个拉丁字母里只有 ``X`` 是各站公认的「保密」写法 (导演栏); 其余单字母可能是真值 (测试 / 厂牌), 要判请用 ``is_single_latin_letter`` 在来源解析处针对具体站点处理.
_SECRET_LETTERS = frozenset({"x"})


def is_placeholder_label(value: str | None) -> bool:
    """导演 / 系列 / 片商 / 发行商的占位值: 空、没有字母数字、纯数字 (``003``)、``X``、占位词表里的词.

    证据 (2026-12 开发库): 导演 ``003`` (MIDD-351, 各站都带)、``X`` (SSNI 等 30 余部)、系列 ``B`` (NHDTB-702 等 6 部, 只有 javbus 给)、
    发行商 ``----`` (avbase). 单个汉字 / 假名不算 (真实厂牌 / 导演艺名可以是单字).
    """
    if value is None:
        return True
    folded = _fold(value)
    if not any(ch.isalnum() for ch in folded) or folded.isdigit():
        return True
    return folded in _SECRET_LETTERS or folded in _LABEL_FIELD_WORDS


def is_single_latin_letter(value: str | None) -> bool:
    """单个拉丁字母 (``B``). 不在通用判定里: 系列 ``B`` 只有 javbus 给 (NHDTB / SW 的 6 部), 在 javbus 解析器里针对来源处理."""
    return value is not None and _SINGLE_LATIN.fullmatch(_fold(value)) is not None


def split_placeholders(values: list[str]) -> tuple[list[str], list[str]]:
    """名单 → (保留的, 被判为占位的)."""
    kept: list[str] = []
    dropped: list[str] = []
    for value in values:
        (dropped if is_placeholder(value) else kept).append(value)
    return kept, dropped
