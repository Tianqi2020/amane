"""(fork) minnano 演员页「人物 / 来歴・略歴 / エピソード」三个区块 → 简介 (``actor/sites/minnano.py`` 调用).

区块是站点用户编写的自由文本, 换行写成转义过的 ``<br />``. 只取成句的经历; 以下几类不是简介, 删除:

- 「プロフィールは…（1）生年月日…（2）サイズ…としていた。」: 旧艺名时期自报的生日与三围, 与现在的资料对不上.
- 艺名与事务所的箭头链 (「A」[…]→(…)→「B」[…]) 与没有句号的罗列.
- 写着生日或三围数值的句子, 与说自报年龄变小了的句子: 资料栏另有, 多半也是旧值.
- 写本名的句子与在风俗店的在籍、勤务信息 (不公开的个人信息)、「…は不明。」、小标题 (「所属事務所変遷。」)、前半句已删的残句.
- 访客对身体与性行为的描述; 引号里的 (作品名) 不算.
- 「…と重複しています」的重复条目提示; 「…は同姓同名の別人」和它后面的内容 (写的是那位同名的人).

一个区块里没有一句讲经历 (写了年份, 或写了出道、改名、移籍、引退等) 时整块不取: 那是访客的评论或零碎备注, 标签与经历没有区别.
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
_NO_CONTENT = re.compile(
    r"本名|(?:風俗|デリヘル|ソープ|ヘルス)[^。]*(?:在籍|勤務)|と重複して(?:いる|います)|^と(?:する|して)|^[^、。]{1,16}は(?:不明|非公開|未公表)(?:である)?。$|^[^、。「『\d]*(?:変遷|履歴|一覧)。?$"
)
_STATS = re.compile(
    r"生年月日|誕生日[^。]*?\d{1,2}\s*月\s*\d{1,2}\s*日|\d{1,2}\s*月\s*\d{1,2}\s*日\s*生まれ|(?:年齢|\d\s*歳)[^。]*若く|スリーサイズ[^。]*?\d{2}|[BＢ]\s*\d{2,3}[^。]{0,16}?[WＷ]\s*\d{2}"
)
_QUOTED = re.compile(r"「[^」]*」|『[^』]*』")
_BODY_TALK = re.compile(r"生姦|中出し|[まマ]ンコ|結合部|名器|豊胸|巨乳化|巨尻化")
_URL = re.compile(r"\s*https?://[!-~]+")
_ITEM_NUMBER = re.compile(rf"^{_NUMBER}\s*")
_NAMESAKE = re.compile(r"(?:同姓同名|同名)[^。\n]*別人")
_CAREER = re.compile(
    r"\d{4}\s*年|\d{4}\s*[./]\s*\d{1,2}|デビュー|改名|改称|移籍|引退|復帰|復活|卒業|受賞|加入|契約|結成|メンバー"
    r"|活動(?:を)?(?:開始|休止|再開|終了)|所属事務所(?:を|の)?変更"
)
"""讲经历的句子. 「所属事務所は「…」。」只说现状, 不算."""
_ENDING = re.compile(rf"(?:[。！？!?…][）)」』]*|(?:た|いる|ある|なる|する|です|ます|である|だった|ない)){_NOTE}$")
"""一行算不算成句: 以句末标点结尾, 或没写句号但以谓语结尾; 名词结尾的是罗列与小标题."""
_CONTINUES = ("、", "，", ",")


def parse_minnano_overview(page: Selector) -> str | None:
    """三个区块里成句的经历, 区块之间空一行; 没有为 ``None``."""
    sections: list[list[str]] = []
    for heading in page.xpath('//div[@id="profile-data"]//h4'):
        if "".join(heading.xpath("./text()").getall()).strip() not in SECTIONS:
            continue
        nodes = heading.xpath('./following-sibling::*[1][self::p][contains(@class,"wiki")]//text()').getall()
        lines = narrative_lines("".join(nodes))
        if any(_CAREER.search(line) for line in lines):
            sections.append(lines)
    return "\n\n".join("\n".join(lines) for lines in sections) or None


def narrative_lines(text: str) -> list[str]:
    """一个区块的原文 → 成句的行."""
    rows = (_URL.sub("", row).strip() for row in _BREAK.sub("\n", text).split("\n"))
    text = _OLD_PROFILE.sub("", "\n".join(row for row in rows if row))
    out: list[str] = []
    pending = ""  # 句子中途换行 (行尾是顿号) 的前半句
    for row in text.split("\n"):
        line = pending + row
        pending = ""
        if _NAMESAKE.search(line):
            break
        if not line or _OLD_ITEM.match(line) or _CHAIN.search(line):
            continue
        if line.endswith(_CONTINUES):
            pending = line
            continue
        sentences = (s for s in _SENTENCE.findall(_ITEM_NUMBER.sub("", line)) if s)
        kept = "".join(s for s in sentences if not _dropped(s)).strip()
        if _ENDING.search(kept):
            out.append(kept)
    return out


def _dropped(sentence: str) -> bool:
    return bool(
        _NO_CONTENT.search(sentence.strip()) or _STATS.search(sentence) or _BODY_TALK.search(_QUOTED.sub("", sentence))
    )
