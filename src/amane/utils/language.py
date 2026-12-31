"""文本语言判定启发式.

仅服务于"目标语言是否已满足, 是否需要翻译"的决策, 不追求通用语言识别.
适用范围是句子级文本 (标题 / 简介), 判据取字符证据:
- 假名: 句子级日文必然出现, 纯汉字写法只出现在词级 (标签/人名), 不在适用范围内.
- 汉字: 与日文共用, 故须先排除假名. 中文简繁是字形差异, 由内置 zhconv 完成, 不经 LLM.
- 其余含字母: 其他语系, 按目标语言决定是否翻译. 无字母的数字与符号无需翻译.
"""

import re
import unicodedata

from ..enums import Language

# 平假名 + 片假名 + 半角片假名 (U+FF66-FF9D). 区间不得覆盖中点 U+30FB: 中文标题常用它分隔, 覆盖会把中文判成日文.
KANA = re.compile(r"[\u3041-\u3096\u30a1-\u30fa\u30ff\uff66-\uff9d]")

# 汉字: 基本区 + 扩展 A + 兼容区. 日文汉字同样命中, 故只在无假名时作为"中文"的判据.
HAN = re.compile(r"[\u3400-\u4dbf\u4e00-\u9fff\uf900-\ufaff]")

# 任意文字系统的字母 (拉丁 / 西里尔 / 韩文等), 不含数字与标点.
LETTER = re.compile(r"[^\W\d_]")


def is_chinese_target(target: Language) -> bool:
    return target in (Language.ZH_CN, Language.ZH_TW)


def has_kana(s: str) -> bool:
    """文本是否含假名 (平/片/半角片假名). 句子级文本中等价于"是日文"."""
    return bool(KANA.search(s))


_LATIN = re.compile(r"[A-Za-z]")


def is_romanized(s: str) -> bool:
    """文本是罗马字写法: 含拉丁字母, 且没有假名与汉字."""
    s = unicodedata.normalize("NFKC", s)  # 全角拉丁字母也算罗马字; 半角片假名归一后仍是假名
    return bool(_LATIN.search(s)) and not has_kana(s) and not has_han(s)


def has_han(s: str) -> bool:
    """文本是否含汉字. 日文汉字同样命中, 调用方须先排除假名."""
    return bool(HAN.search(s))


def has_letter(s: str) -> bool:
    """文本是否含任意字母. 纯数字与纯符号返回 ``False``."""
    return bool(LETTER.search(s))


def needs_llm_translation(s: str, target: Language) -> bool:
    """文本译至 ``target`` 是否需要 LLM (跨语系).

    假名判日文, 汉字判中文; 中文 (含简繁互转, 共用字) 一律返回 ``False``, 交由 zhconv 处理.
    其余含字母的文本按目标语言判定; 无字母 (数字 / 符号 / emoji) 无需翻译.
    """
    if not s:
        return False
    if has_kana(s):
        return target != Language.JP
    if has_han(s):
        return False
    if has_letter(s):
        return target != Language.EN
    return False


def tag_needs_translation(s: str, target: Language) -> bool:
    """标签译至 ``target`` 是否要经译名表 / LLM.

    标签是词级文本. 目标是中文时只有含假名的标签要翻: 纯汉字标签由 ``utils/glyphs.py::to_target_glyphs``
    做确定的字形转换, 纯拉丁字母、数字与符号的标签原样保留, 两者都不经 LLM、不写译名表.
    目标是英文或日文时, 含汉字、假名或字母的都要翻; 已是目标语言的 (日文目标遇假名, 英文目标遇纯字母)
    与无字母的数字符号除外.
    """
    if not s:
        return False
    if has_kana(s):
        return target != Language.JP
    if is_chinese_target(target):
        return False
    if has_han(s):
        return True
    if has_letter(s):
        return target != Language.EN
    return False


REPLACEMENT_CHAR = "�"


def is_garbled(s: str) -> bool:
    """文本含解码失败的替换字符 U+FFFD: 来自被截断或错解码的字节, 不是有效取值."""
    return REPLACEMENT_CHAR in s


def is_cp932_encodable(ch: str) -> bool:
    try:
        ch.encode("cp932")
    except UnicodeEncodeError:
        return False
    return True


def looks_chinese_not_japanese(s: str) -> bool:
    """句子级标题是否只可能是中文: 无假名, 且含日文字符集 (JIS X 0208 / cp932) 编不出的汉字.

    简体专有字形在日文字符集里没有, 日文新旧字体都有; 纯汉字日文标题只含日文字符集内的汉字, 不会命中.
    """
    if has_kana(s):
        return False
    return any(HAN.match(ch) and not is_cp932_encodable(ch) for ch in s)


def is_chinese_with_kana(s: str) -> bool:
    """(fork) 中文文字里夹着少量假名 (多是人名): 有简体专有字形的汉字 (日文字符集外, 至少 2 个), 假名又不多.
    口径同演员简介的 ``text_language``."""
    kana = sum(1 for ch in s if has_kana(ch))
    zh_only = sum(1 for ch in s if has_han(ch) and not is_cp932_encodable(ch))
    return kana > 0 and zh_only >= 2 and kana < max(5, 0.3 * (kana + sum(1 for ch in s if has_han(ch))))
