"""(fork) minnano 演员页「人物 / 来歴・略歴 / エピソード」三个区块 → 简介 (``actor/sites/minnano.py`` 调用).

区块是站点用户编写的自由文本, 换行写成转义过的 ``<br />``. 只去掉两类, 其余原样保留 (清单 R-38; 私事、露骨描写、生日三围、不讲经历的
句子都照留):

- 评论: 写的人的感想与好坏评价, 给编辑和管理员的留言. 观后感段落与转贴的论坛帖从开头那一行起整段去掉.
- 猜测: 推测、传闻、疑问句. 括号里的推定年龄只去掉括号.

另外处理的只有版面残留: 网址、广告链接串、只剩符号的行; 行尾是顿号的和下一行接成一句. 「…は同姓同名の別人」和它后面的内容写的是那位
同名的人, 不取.
"""

from __future__ import annotations

import re

from parsel import Selector

SECTIONS: tuple[str, ...] = ("人物", "来歴・略歴", "エピソード")

_BREAK = re.compile(r"<br\s*/?>", re.IGNORECASE)
_NOTE = r"(?:[^\S\n]*[（(][^（()）。\n]{1,40}[）)])*"
# 句号后面紧跟的括号注记 (「…へ移籍。（2015年3月）」) 属于前一句; 括号、引号里的句号不断句.
_SENTENCE = re.compile(rf"(?:「[^」]*」|『[^』]*』|（[^）]*）|\([^)]*\)|[^。])*(?:。[）)」』]*{_NOTE}|$)")
_QUOTED = re.compile(r"「[^」]*」|『[^』]*』")
_GUESS = re.compile(
    r"思われ|推測|推定|推察|可能性|疑惑|おそらく|恐らく|考えられる|かんがえられる|妥当|有り得ない|有りえない"
    r"|かも(?:しれ|知れ|[。？?…]|$)|(?:だ|る|た)らしい|だろう|でしょう|[？?][！!？?）)]*$|たのか[！!。]?$"
    r"|模様(?:だ|である|[。）)]|$)|と判断できる|ようである|ようだ[。]|みたい[。]?$|気がする|筈だが"
    r"|と言われている。?$|噂があ|という噂|有名なはなし"
)
_COMMENT = re.compile(
    # 感想与好坏评价
    r"期待され|期待したい|望まれる|そそる|興奮する|味わえます|劣化しだして|典型的な|仕来り|お決まりの|エセ|正真正銘|感じがする|堪能してください|愛しい|大胆披露"
    r"|汚マンコ|グロマン|汚いオマンコ|いやらしい(?:オ)?マンコ|(?:綺麗な|案外綺麗)[^、。]{0,16}(?:オ)?マンコ|オマンコ[はも][^、。]{0,6}綺麗"
    r"|エロイものだった|綺麗な形|きれいな形|美しい。?$|顔が最高|名器である|ナイスバデ|エロバデ|淫乱[！!]"
    r"|^[^、。]{0,8}美[人女]$|つまらない|格堕ち|新鮮味はない|体は最高|良し[！!]|信憑性に欠ける|信頼しにくい|有り得ない数字"
    r"|(?:素敵|かわいい|可愛い|綺麗です|最高)(?:です)?(?:よ|ね)?[。！!]*$"
    # 给别的读者、编辑、管理员的话
    r"|管理人|確認お願いします|と重複して(?:いる|います)|嫌ならみなさんな|と思いますけど"
)
_COMMENT_BLOCK = re.compile(r"感想|ライターコメント|名無しさん|ちゃんねる[\s　]*から")
"""这一行起到区块末尾都是评论 (观后感、宣传式点评、转贴的论坛帖)."""
_ASIDE = re.compile(r"[（(](?:[^（()）\n]*推定年齢[^（()）\n]*|王道)[）)]")
"""括号里只是推测或评语的: 只去掉括号, 事实照留."""
_GUESS_TAIL = re.compile(r"[＝=][^＝=。]*か[？?]$")
"""事实后面接一句「＝…か？」: 只去掉后半."""
_SPAM = re.compile(r"<a\s+href=|\[url=|\[link=", re.IGNORECASE)
_URL = re.compile(r"\s*https?://[!-~]+")
_NAMESAKE = re.compile(r"(?:同姓同名|同名)[^。\n]*別人")
_WORD = re.compile(r"\w")
_CONTINUES = ("、", "，", ",")


def parse_minnano_overview(page: Selector) -> str | None:
    """三个区块去掉评论和猜测后的原文, 区块之间空一行; 没有为 ``None``."""
    sections: list[str] = []
    for heading in page.xpath('//div[@id="profile-data"]//h4'):
        if "".join(heading.xpath("./text()").getall()).strip() not in SECTIONS:
            continue
        nodes = heading.xpath('./following-sibling::*[1][self::p][contains(@class,"wiki")]//text()').getall()
        if lines := cleaned_lines("".join(nodes)):
            sections.append("\n".join(lines))
    return "\n\n".join(sections) or None


def cleaned_lines(text: str) -> list[str]:
    """一个区块的原文 → 留下的行."""
    rows = (row.strip() for row in _BREAK.sub("\n", text).split("\n"))
    out: list[str] = []
    pending = ""  # 句子中途换行 (行尾是顿号) 的前半句
    for row in rows:
        if _SPAM.search(row):
            continue
        row = _URL.sub("", row).strip()
        if not row:
            continue
        line = pending + row
        pending = ""
        if _NAMESAKE.search(line) or _COMMENT_BLOCK.search(line):
            break
        if line.endswith(_CONTINUES):
            pending = line
            continue
        line = _GUESS_TAIL.sub("", _ASIDE.sub("", line))
        kept = "".join(s for s in _SENTENCE.findall(line) if s and not _dropped(s)).strip()
        if _WORD.search(kept):
            out.append(kept)
    if _WORD.search(pending) and not _dropped(pending):
        out.append(pending)
    return out


def _dropped(sentence: str) -> bool:
    unquoted = _QUOTED.sub("", sentence).strip()
    return bool(_GUESS.search(unquoted) or _COMMENT.search(unquoted))
