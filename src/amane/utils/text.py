"""长文本归一: 把上游的 HTML 片段 / 实体 / 异体空白收成纯文本.

调用时机是「聚合输出 + 落库写入」两处, 因此必须幂等 — 实体解码排在标签处理之前,
``&lt;br&gt;`` 与 ``<br>`` 都收成换行, 二次调用不再变化 (代价是实体编码的标签也当标签处理).
唯一例外是上游**双重编码**的实体 (``&amp;amp;``): 每次调用再解一层 — 这正落在它想要的字符上.

段落用空行 (``\\n\\n``) 表示, 单个 ``\\n`` 表示折行: Kodi 逐行折行, Emby / Jellyfin 按
markdown 渲染时只有空行才分段.
"""

from __future__ import annotations

import html
import re

_LINE_BREAK = re.compile(r"(?i)<br\s*/?>")
_BLOCK_END = re.compile(r"(?i)</(?:p|div|li|h[1-6]|tr|td|section|article)\s*>")
# 标签名以字母开头, 避免把 ``5 < 6 > 4`` 这类数学文本当标签忽略.
_TAG = re.compile(r"</?[a-zA-Z][a-zA-Z0-9-]*(?:\s[^<>]*?)?/?>")
_UNICODE_SPACES = re.compile("[\u00a0\u1680\u2000-\u200a\u202f\u205f\u3000]")
_BLANK_RUN = re.compile(r"\n{3,}")
# XML 1.0 非法字符 (C0 除 \t\n\r, C1, 孤立代理, BOM 与非字符).
_ILLEGAL_XML = re.compile("[\x00-\x08\x0b\x0c\x0e-\x1f\x7f-\x9f\ud800-\udfff\ufeff\ufffe\uffff]")


def strip_illegal_xml_chars(text: str) -> str:
    """去掉无法写进 XML 的字符; 写 NFO 前的兜底 (存量数据可能仍带脏字符)."""
    return _ILLEGAL_XML.sub("", text)


def normalize_long_text(value: str | None) -> str | None:
    """长文本字段 (简介等) → 纯文本; 无有效内容返回 None."""
    if value is None:
        return None
    text = html.unescape(value)
    text = _LINE_BREAK.sub("\n", text)
    text = _BLOCK_END.sub("\n\n", text)
    text = _TAG.sub("", text)
    text = text.replace("\r\n", "\n").replace("\r", "\n")
    text = _UNICODE_SPACES.sub(" ", text)
    text = strip_illegal_xml_chars(text)
    text = "\n".join(line.strip() for line in text.split("\n"))
    return _BLANK_RUN.sub("\n\n", text).strip() or None


# DMM 简介常见的宣传套话: 特集入口 (「特集…はこちら」从特集处删到行尾, 之前的正文保留)、配信方法声明, 以及被一长串 ``-`` 夹住的特典 / キャンペーン通知段.
# 特集必须在行首或标点 / 空白 / 符号之后, 正文里的「この特集はこちら…」不算.
_PROMO_FEATURE = re.compile(
    r"(?:^|(?<=[。！!？?\s▼▽■□◆◇●○★☆]))[▼▽■□◆◇●○★☆※ \t]*特集[^\n]*?はこちら[^\n]*", re.MULTILINE
)
_PROMO_DELIVERY = re.compile(r"[ \t]*※[ \t]*配信方法によって収録内容が異なる場合があります。?")
# 两端必须是完整的横线段 (前后不再是 -), 一整条横线不会自己夹住自己.
_PROMO_BOXED = re.compile(r"(?<!-)-{10,}(?!-)(.*?)(?<!-)-{10,}(?!-)", re.DOTALL)
# 夹住的内容含这些明确的宣传词才是通知段; 正文里偶然用长横线分隔场景时不删.
_PROMO_BOXED_KEYWORDS = ("特典", "キャンペーン", "セール", "プレゼント", "期間限定")

# 中文机翻版的同一批套话: 配信方法声明 (措辞随机翻变化) 与它之后的特辑 / 商店入口. 声明总在简介末尾,
# 其后含入口用语的整段一并去掉, 否则只去声明本身.
_ZH_DELIVERY = re.compile(
    r"[*＊]?[ \t]*(?:根据[^\s，,。]{1,8}[，,]\s*)?(?:录制的?|视频)?内容可能(?:会)?[^。\n]{0,20}?(?:不同|而异|差异)。?(?:方法。)?"
)
_ZH_PROMO_WORDS = (
    "特辑",
    "特集",
    "特别报道",
    "特色",
    "点击",
    "点此",
    "单击",
    "此处",
    "品牌",
    "商店",
    "促销",
    "超值",
    "实时聊天",
    "特价",
    "优惠",
    "特殊功能",
    "特别功能",
)
# 活动结束通知 (「[第 1 部分 50% 折扣] 已结束。…添加时不会进行单独联系。 *特典信息等详情请点击此处」), 前后的横线同样被机翻打散.
_ZH_SALE_NOTICE = re.compile(
    r"(?:-[\s-]*)?[\[【][^\]】\n]{0,40}[\]】]\s*已经?结束。.*?(?:单独|另行)(?:联系|通知)[^。\n]{0,6}。?"
    r"(?:\s*[*＊][^\n*-]{0,40}(?:详情|详细|更多)[^\n*-]{0,30}?(?:点击此处|点击这里|访问)[\s-]*)?",
    re.DOTALL,
)
# 活动通知的零散句 (开头的括号已丢失时): 「对于符合…条件的客户…」「添加日期和时间…不会…通知。」, 以及把「配信方法」直译留下的声明.
_ZH_SALE_SENTENCES = re.compile(
    r"对于符合获得[^。\n]{0,20}条件的(?:顾客|客户)[^。\n]*。\s*|添加日期和时间[^。\n]*。\s*"
    r"|[※*＊]?\s*根据配信方法[^。\n]*?(?:不同|而异)[^。\n]*。"
)
# 特辑 / 实时聊天等商店入口句, 从入口词删到行尾 (句中必须带「点击」类用语).
_ZH_FEATURE = re.compile(
    r"(?:特别)?(?:特辑|特集|特别报道|特殊功能|特别功能|实时聊天)[^\n]{0,120}?(?:点击|单击|点此|在这里)[^\n]*"
)
# 「特典」被译成「特权」的整段通知: 横线被机翻打散成 ``---- - ----``.
_ZH_PRIVILEGE = re.compile(r"[*＊]?[ \t]*(?:特权|奖金|奖励|特典)信息等详情请点击此处[\s-]*")


def _drop_promo_box(match: re.Match[str]) -> str:
    return "" if any(word in match.group(1) for word in _PROMO_BOXED_KEYWORDS) else match.group(0)


def _drop_zh_delivery(text: str) -> str:
    match = _ZH_DELIVERY.search(text)
    if match is None:
        return text
    tail = text[match.end() :]
    if not tail.strip() or any(word in tail for word in _ZH_PROMO_WORDS):
        return text[: match.start()]
    return text[: match.start()] + tail


def strip_promo_boilerplate(value: str | None) -> str | None:
    """去掉简介里的宣传套话 (翻译与比对之前); 清空后返回 None. 幂等, 日文原文与中文机翻版都处理."""
    if value is None:
        return None
    text = _PROMO_BOXED.sub(_drop_promo_box, value)
    text = _PROMO_FEATURE.sub("", text)
    text = _PROMO_DELIVERY.sub("", text)
    text = _ZH_SALE_NOTICE.sub("", text)
    text = _ZH_SALE_SENTENCES.sub("", text)
    text = _ZH_PRIVILEGE.sub("", text)
    text = _drop_zh_delivery(text)
    text = _ZH_FEATURE.sub("", text)
    text = "\n".join(line.rstrip() for line in text.split("\n"))
    return _BLANK_RUN.sub("\n\n", text).strip() or None
