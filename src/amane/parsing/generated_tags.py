"""旧 NFO 里的生成型标签与拼坏的标签: 判定与拆分的纯函数.

旧工具 (MDCx 等) 与本程序整理时把文件属性、片商、番号前缀、促销活动也写进 ``<genre>`` / ``<tag>``,
这些不是影片类型, 导入时丢弃; 库里已有的由 ``NFO_TAG_REPAIR`` 按同一口径清理.
"""

import re
import unicodedata  # (fork)
from collections.abc import Collection, Iterable, Mapping, Sequence
from typing import TYPE_CHECKING

from ..enums import NfoTagCategory
from ..utils.name_key import match_key
from .file_info import NFO_DEFINITION_LABELS

if TYPE_CHECKING:
    from ..config import NfoTagRule

__all__ = [
    "GLUED_PART_TAG",
    "LABEL_FIELDS",
    "clean_imported_tags",
    "is_generated_tag",
    "is_maker_tag",
    "is_promo_tag",
    "number_prefixes",
    "split_glued_tag",
]

NfoTagRules = Mapping[NfoTagCategory, "NfoTagRule"]

LABEL_FIELDS: dict[str, str] = {
    **dict.fromkeys(("片商", "制作商", "製作商", "制作", "製作", "厂商", "片廠"), "studio"),
    **dict.fromkeys(("发行商", "發行商", "发行", "發行", "厂牌", "廠牌"), "publisher"),
    **dict.fromkeys(("系列",), "series"),
    **dict.fromkeys(("导演", "導演", "监督", "監督"), "directors"),
    # 文件属性与演员另有来源, 标签里的副本直接丢弃.
    **dict.fromkeys(("分辨率", "解析度", "清晰度", "帧率", "幀率", "演员", "演員", "女优", "女優"), "drop"),
}
"""旧工具以「标签名: 值」混写进标签的字段: 值为拆回的条目字段, ``drop`` 表示整条丢弃."""

_LABEL_RE = re.compile(r"^\s*([^\s:：]{1,4})\s*[:：]\s*(.*?)\s*$")
_COLON_RE = re.compile(r"\s*[:：]\s*")
_FRAME_RATE_RE = re.compile(r"\d+(?:\.\d+)?\s*fps", re.IGNORECASE)
_DEFINITIONS = frozenset(label.casefold() for label in NFO_DEFINITION_LABELS)
_VALUE = "{value}"

_BUILTIN_VALUELESS = frozenset({"中文字幕"})
"""MDCx 写的无值标记; 与本程序默认写法相同, 但不依赖设置."""

_PROMO_RE = re.compile(r"[%％]\s*(?:OFF|オフ)|セール(?!ス)|キャンペーン(?!ガール)", re.IGNORECASE)
"""DMM / MGS 的促销活动名 (``50％OFFセール第7弾`` 等), 不是影片类型. ``セールスマン`` 与 DMM 分类 ``キャンペーンガール`` 不算."""

_GLUE_DOTS = "·・･•‧∙"
_GLUED_RE = re.compile(rf"^(?P<head>.+?)\s*[{_GLUE_DOTS}]\s*4P$", re.IGNORECASE)
_THREE_P_RE = re.compile(r"^3P$", re.IGNORECASE)
GLUED_PART_TAG = "3P・4P"
"""DMM 的分类名 ``3P・4P``; MDCx 按中点拆开并丢掉 ``3P`` 后, ``4P`` 粘在下一个标签后面."""


def _norm(text: str) -> str:
    """比较用: 冒号两侧的空白去掉, 全角冒号换半角, 不分大小写."""
    return _COLON_RE.sub(":", text.strip()).casefold()


def _template_match(category: NfoTagCategory, template: str, name: str) -> bool:
    template = template.strip()
    if not template:
        return False
    if _VALUE not in template:
        return name == _norm(template)
    prefix, _, suffix = (_norm(part) for part in template.partition(_VALUE))
    if not prefix and not suffix:
        # 只有 {value} 的写法与影片类型无法区分, 任何分类都不参与.
        return False
    value = name[len(prefix) : len(name) - len(suffix)] if len(name) > len(prefix) + len(suffix) else ""
    if not value or not (name.startswith(prefix) and name.endswith(suffix)):
        return False
    value = value.strip()
    if category is NfoTagCategory.DEFINITION:
        return value in _DEFINITIONS
    if category is NfoTagCategory.FRAME_RATE:
        return _FRAME_RATE_RE.fullmatch(value) is not None
    return True


def number_prefixes(number: str | None) -> set[str]:
    """番号的前缀写法 (比较用, 已转小写): 首段 (``116SHN-040`` 得 ``116shn``, ``T28-595`` 得 ``t28``) 与开头的字母."""
    if not number:
        return set()
    text = number.strip()
    out: set[str] = set()
    head = re.split(r"[-_\s]", text, maxsplit=1)[0]
    if head and head != text:
        out.add(head.casefold())
    letters = re.match(r"[A-Za-z]+", text)
    if letters is not None:
        out.add(letters.group().casefold())
    return out


def is_promo_tag(name: str) -> bool:
    return _PROMO_RE.search(name) is not None or _is_thanksgiving_sale(name)  # (fork) 感謝祭


# (fork) ↓
_THANKSGIVING_RE = re.compile(r"(?<!ファン)感謝祭")


def _is_thanksgiving_sale(name: str) -> bool:
    """「ネクストグループ感謝祭」一类的限时促销. 单独的「感謝祭」是 javdb 繁中对 DMM「ファン感謝・訪問」的译名, 不算.

    先做 NFKC (半角片假名)、去掉全部空白、简体「谢」折成「謝」, 只用于这一项: 别的促销词按原样匹配.
    """
    text = "".join(unicodedata.normalize("NFKC", name).split()).replace("谢", "謝")
    return text != "感謝祭" and _THANKSGIVING_RE.search(text) is not None


# (fork) ↑


def is_generated_tag(name: str, rule_sets: Iterable[NfoTagRules] = (), number: str | None = None) -> bool:
    """标签是不是生成型 (不是影片类型): 文件属性标记、片商 / 发行商等「名: 值」伪标签、番号前缀、促销活动名.

    ``rule_sets`` 是各套 NFO 标签写法 (当前设置与默认设置都要给), 其中除影片类型外的每类按模板匹配,
    ``{value}`` 当通配; 分辨率与帧率另要求值落在各自的取值域里, 只有 ``{value}`` 的片商 / 发行商写法不参与.
    ``number`` 是影片番号, 用来认出与番号前缀相同的标签.
    """
    text = name.strip()
    if not text:
        return False
    normed = _norm(text)
    if normed in _BUILTIN_VALUELESS or is_promo_tag(text):
        return True
    label = _LABEL_RE.match(text)
    if label is not None and label.group(1) in LABEL_FIELDS:
        return True
    if normed in number_prefixes(number):
        return True
    return any(
        _template_match(category, rule.template, normed)
        for rules in rule_sets
        for category, rule in rules.items()
        if category is not NfoTagCategory.GENRES
    )


_MIN_BRAND_KEY = 4
"""片商 / 发行商名字的比对键至少这么长才拿来判「标签是厂牌名」, 短名 (「MAX」「Red」) 与普通词撞车太多."""
_HAS_CJK = re.compile(r"[぀-ヿ㐀-鿿豈-﫿ｦ-ﾟ]")


def _brand_keys(maker: str) -> set[str]:
    """片商 / 发行商名字的厂牌键: 整个名字, 与第一个空白前的部分 (「ながえSTYLE premiere」得「ながえSTYLE」, 厂牌子线名带英文后缀)."""
    keys = {match_key(maker)}
    first = maker.split()[0] if maker.split() else ""
    if first:
        keys.add(match_key(first))
    return {key for key in keys if len(key) >= _MIN_BRAND_KEY}


def is_maker_tag(tag: str, makers: Iterable[str | None], *, raw_names: Iterable[str] = ()) -> bool:
    """标签其实是这部片的片商 / 发行商名 (站点官网、旧工具把厂牌写进分类 / 标签; 「长江STYLE」是发行商「ながえSTYLE」), 不是影片类型.

    判定: 标签 (或它翻译前的原文 ``raw_names``) 的比对键等于片商 / 发行商的厂牌键, 或以它开头、后面只跟拉丁字母与数字
    (「ながえSTYLE PREMIUM」属于「ながえSTYLE」). 厂牌键见 ``_brand_keys``; 太短的名字不判. 按模式判断, 不依赖具体名字."""
    brands = {key for maker in makers if maker for key in _brand_keys(maker)}
    if not brands:
        return False
    for text in (tag, *raw_names):
        key = match_key(text)
        for brand in brands:
            if key == brand:
                return True
            rest = key[len(brand) :]
            if key.startswith(brand) and rest.isascii() and rest.isalnum() and not _HAS_CJK.search(rest):
                return True
    return False


def split_glued_tag(name: str, known_keys: Collection[str] | None = None) -> list[str] | None:
    """MDCx 拼坏的 ``X·4P`` 拆成 ``X`` 与 ``3P・4P``; 不是这种写法返回 ``None``.

    DMM 的分类里只有 ``3P・4P`` 含 ``4P``, 所以以 ``·4P`` 结尾而前面还有内容的标签是拼坏的; ``X`` 本身可以带中点
    (``淫乱·ハード系·4P``). 给了 ``known_keys`` 时还要求 ``X`` 的比对键在其中 (库里确有这个标签), 否则不拆.
    """
    matched = _GLUED_RE.match(name.strip())
    if matched is None:
        return None
    head = matched.group("head").strip()
    if not head or _THREE_P_RE.match(head) or head[-1] in _GLUE_DOTS:
        return None
    if known_keys is not None and match_key(head) not in known_keys:
        return None
    return [head, GLUED_PART_TAG]


def clean_imported_tags(
    tags: Sequence[str], rule_sets: Iterable[NfoTagRules] = (), number: str | None = None
) -> list[str]:
    """丢掉生成型标签, 拆开拼坏的标签, 去重保序."""
    rules = list(rule_sets)
    out: dict[str, None] = {}
    for tag in tags:
        if is_generated_tag(tag, rules, number):
            continue
        for part in split_glued_tag(tag) or [tag]:
            if not is_generated_tag(part, rules, number):
                out.setdefault(part)
    return list(out)
