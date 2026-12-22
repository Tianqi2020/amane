"""(fork) minnano 演员页「人物 / 来歴・略歴 / エピソード」三个区块 → 简介 (``actor/sites/minnano.py`` 调用).

区块是站点用户编写的自由文本, 换行写成转义过的 ``<br />``. 只取成句的经历; 以下几类不是简介, 删除:

- 「プロフィールは…（1）生年月日…（2）サイズ…としていた。」: 旧艺名时期自报的生日与三围, 与现在的资料对不上.
- 艺名与事务所的箭头链 (「A」[…]→(…)→「B」[…]) 与没有句号的罗列.
- 写着生日或三围数值的句子: 资料栏另有, 多半也是旧值.
- 写本名的句子 (不公开的个人信息)、「…は不明。」.

只剩「所属事務所は「…」。」这样的句子, 或通篇没有平假名 (「所属事務所変遷。」一类的小标题) 时算没有简介.
"""

from __future__ import annotations

import re

from parsel import Selector

SECTIONS: tuple[str, ...] = ("人物", "来歴・略歴", "エピソード")

_BREAK = re.compile(r"<br\s*/?>", re.IGNORECASE)
_NUMBER = r"[（(]\s*\d+\s*[）)]"
_TAIL = r"と(?:して|なって)(?:いた|いる)。?|とする。?"
# 引子占一行或接在前一句后面; 条目各占一行或连写. 没有收尾句时删除到最后一个条目为止.
_OLD_PROFILE = re.compile(rf"[^。\n]*プロフィールは[^。\n]*\n?(?>[^\S\n]*{_NUMBER}[^。\n]*\n?)*(?:{_TAIL})?。?")
_OLD_ITEM = re.compile(rf"^{_NUMBER}[^。\n]*(?:生年月日|サイズ|カップ)|^(?:{_TAIL})$")
_CHAIN = re.compile(r"[→↓⇒⇨➡]")
_NOTE = r"(?:[^\S\n]*[（(][^（()）。\n]{1,40}[）)])*"
# 句号后面紧跟的括号注记 (「…へ移籍。（2015年3月）」) 属于前一句.
_SENTENCE = re.compile(rf"[^。]*(?:。[）)」』]*{_NOTE}|$)")
_NO_CONTENT = re.compile(r"本名|^[^、。]{1,16}は(?:不明|非公開|未公表)(?:である)?。$")
_STATS = re.compile(
    r"(?:生年月日|誕生日)[^。]*?\d{1,2}\s*月\s*\d{1,2}\s*日|スリーサイズ[^。]*?\d{2}|[BＢ]\s*\d{2,3}[^。]{0,16}?[WＷ]\s*\d{2}"
)
_URL = re.compile(r"\s*https?://[!-~]+")
_ITEM_NUMBER = re.compile(rf"^{_NUMBER}\s*")
_AFFILIATION = re.compile(r"^所属(?:事務所)?は[^。]*。$")
_ENDING = re.compile(rf"(?:[。！？!?…][）)」』]*|(?:た|いる|ある|なる|する|です|ます|である|だった|ない)){_NOTE}$")
"""一行算不算成句: 以句末标点结尾, 或没写句号但以谓语结尾; 名词结尾的是罗列与小标题."""
_HIRAGANA = re.compile(r"[ぁ-ゖ]")
_CONTINUES = ("、", "，", ",")


def parse_minnano_overview(page: Selector) -> str | None:
    """三个区块里成句的经历, 区块之间空一行; 没有为 ``None``."""
    sections: list[list[str]] = []
    for heading in page.xpath('//div[@id="profile-data"]//h4'):
        if "".join(heading.xpath("./text()").getall()).strip() not in SECTIONS:
            continue
        nodes = heading.xpath('./following-sibling::*[1][self::p][contains(@class,"wiki")]//text()').getall()
        if lines := narrative_lines("".join(nodes)):
            sections.append(lines)
    if all(_AFFILIATION.match(line) for lines in sections for line in lines):
        return None
    text = "\n\n".join("\n".join(lines) for lines in sections)
    return text if _HIRAGANA.search(text) else None


def narrative_lines(text: str) -> list[str]:
    """一个区块的原文 → 成句的行."""
    rows = (_URL.sub("", row).strip() for row in _BREAK.sub("\n", text).split("\n"))
    text = _OLD_PROFILE.sub("", "\n".join(row for row in rows if row))
    out: list[str] = []
    pending = ""  # 句子中途换行 (行尾是顿号) 的前半句
    for row in text.split("\n"):
        line = pending + row
        pending = ""
        if not line or _OLD_ITEM.match(line) or _CHAIN.search(line):
            continue
        if line.endswith(_CONTINUES):
            pending = line
            continue
        sentences = (s for s in _SENTENCE.findall(_ITEM_NUMBER.sub("", line)) if s)
        kept = "".join(s for s in sentences if not _NO_CONTENT.search(s.strip()) and not _STATS.search(s)).strip()
        if _ENDING.search(kept):
            out.append(kept)
    return out
