"""(fork) minnano 演员页「人物 / 来歴・略歴 / エピソード」三个区块 → 简介 (``actor/sites/minnano.py`` 调用).

区块是站点用户编写的自由文本, 换行写成转义过的 ``<br />``. 除经历外还有访客的评论与零碎备注, 标签与经历没有区别, 所以只取讲经历的句子:
写了年份, 或写了出道、改名、移籍、所属、引退等; 开头的「…は、日本のAV女優。」也算. 一个区块里只有「所属事務所は「…」。」这样的现状时整块不取.

讲经历的句子里, 以下几类也删除:

- 「プロフィールは…（1）生年月日…（2）サイズ…としていた。」: 旧艺名时期自报的生日与三围, 与现在的资料对不上.
- 艺名与事务所的箭头链 (「A」[…]→(…)→「B」[…]) 与没有句号的罗列.
- 写着生日或三围数值的句子, 与说自报年龄前后不一的句子: 资料栏另有, 多半也是旧值.
- 不公开的个人信息: 本名、在风俗店工作、婚恋、涉案. 访客填写, 没有出处.
- 对身体与性行为的描述; 引号里的 (作品名) 不算.
- 访客的猜测 (「…と思われる。」「…か？」).
- 「…は不明。」、小标题 (「所属事務所変遷。」)、前半句已删的残句、请人核对资料的留言.
- 「…と重複しています」的重复条目提示; 「…は同姓同名の別人」和它后面的内容 (写的是那位同名的人).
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
# 句号后面紧跟的括号注记 (「…へ移籍。（2015年3月）」) 属于前一句; 括号、引号里的句号不断句.
_SENTENCE = re.compile(rf"(?:「[^」]*」|『[^』]*』|（[^）]*）|\([^)]*\)|[^。])*(?:。[）)」』]*{_NOTE}|$)")
_NO_CONTENT = re.compile(
    r"と重複して(?:いる|います)|お願いします|^と(?:する|して)"
    r"|^[^、。]{1,16}は(?:不明|非公開|未公表)(?:である)?。$|^[^、。「『\d]*(?:変遷|履歴|一覧)。?$"
)
_PRIVATE = re.compile(
    r"本名|(?:風俗|デリヘル|ソープ|ヘルス|ピンサロ)[^。]*(?:在籍|勤務|働)|働いて|結婚|離婚|不倫|出産|逮捕|起訴|判決"
)
_STATS = re.compile(
    r"生年月日|誕生日[^。]*?\d{1,2}\s*月\s*\d{1,2}\s*日|[年日]\s*生まれ|(?:年齢|\d\s*歳)[^。]*(?:若く|若返|年上|高くなって)"
    r"|正しい身長|スリーサイズ[^。]*?\d{2}|[BＢ]\s*\d{2,3}[^。]{0,16}?[WＷ]\s*\d{2}"
)
_QUOTED = re.compile(r"「[^」]*」|『[^』]*』")
_BODY_TALK = re.compile(
    r"生姦|中出し|[まマ]ンコ|ペニス|フェラ|アナル|顔射|汁男優|初体験|結合部|名器|豊胸|巨乳化|巨尻化|タトゥー|刺青"
)
_GUESS = re.compile(
    r"思われ|推測|推定|推察|可能性|かも(?:しれ|[。？?]|$)|(?:だ|る|た)らしい|だろう|でしょう|[？?][）)]*$"
)
_BIRTH_NOTE = re.compile(r"[^\S\n]*[（(][^（()）\n]*生まれ[^（()）\n]*[）)]")
"""开头介绍句里名字后面的生日括号: 资料栏另有, 只去掉括号."""
_URL = re.compile(r"\s*https?://[!-~]+")
_ITEM_NUMBER = re.compile(rf"^{_NUMBER}\s*")
_NAMESAKE = re.compile(r"(?:同姓同名|同名)[^。\n]*別人")
_CAREER = re.compile(
    r"\d{4}\s*年|\d{4}\s*[./]\s*\d{1,2}|デビュー|改名|改称|移籍|引退|復帰|復活|卒業|受賞|加入|契約|結成|メンバー"
    r"|活動(?:を)?(?:開始|休止|再開|終了)|所属事務所(?:を|の)?変更|作品に出演|は、?\s*日本の[^。]*(?:女優|モデル|タレント|アイドル|歌手)"
)
_RELATED = re.compile(r"所属|名義|女優名|リリース|発売|出演|専属|監督|出身")
"""不单独算经历, 所在区块另有经历时照取."""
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
    text = _BIRTH_NOTE.sub("", _OLD_PROFILE.sub("", "\n".join(row for row in rows if row)))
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
    unquoted = _QUOTED.sub("", sentence)
    return bool(
        not (_CAREER.search(sentence) or _RELATED.search(sentence))
        or _NO_CONTENT.search(sentence.strip())
        or _PRIVATE.search(sentence)
        or _STATS.search(sentence)
        or _BODY_TALK.search(unquoted)
        or _GUESS.search(unquoted.strip())
    )
