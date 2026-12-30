"""(fork) minnano 演员页「人物 / 来歴・略歴 / エピソード」三个区块 → 简介 (``actor/sites/minnano.py`` 调用).

区块是站点用户编写的自由文本, 换行写成转义过的 ``<br />``. 只去掉两类, 其余原样保留 (清单 R-38; 私事、露骨描写、生日三围、不讲经历的
句子都照留):

- 评论: 写的人的感想与好坏评价, 给编辑和管理员的留言. 观后感段落与转贴的论坛帖从开头那一行起整段去掉.
- 猜测: 推测、传闻、疑问句. 括号里的推定年龄只去掉括号.

评论里还有编者的取舍说明 (「ここでは…を採用する」)、宣传式夸赞和讽刺; 传闻里还有不带推测字样的爆料. 整页是编出来的恶搞履历的
(命中两类以上标志词, 见 ``_is_parody``) 整页不取; 只命中一类恶搞标志词的只去掉带它的那一句. 带着事实的混合句 (年龄对不上、发行记录、现在的工作、别人的资料混进来的提醒) 照留.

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
    r"思われ|推測|推定|推察|おそらく|恐らく|考えられる|かんがえられる|妥当|有り得ない|有りえない"
    # 「可能性」「疑惑」只认下判断的写法 (「可能性がある」「豊胸疑惑あり」); 「可能性を広げた」「疑惑を否定した」是事实
    r"|可能性(?:が|も|は)?(?:非常に|かなり)?(?:ある|あり|高い|高く|大きい|[。）)]|$)"
    r"|疑惑(?:が|も|は)?(?:ある|あり|有|[。）)]|$)"
    r"|かも(?:しれ|知れ|[。？?…]|$)|(?:だ|る|た)らしい|だろう|でしょう|[？?][！!？?）)]*$|たのか[！!。]?$"
    r"|模様(?:だ|である|[。）)]|$)|と判断できる|ようである|ようだ[。]|(?<![てで])みたい[。]?$|気がする|筈だが"
    r"|と言われている。?$|噂があ|という噂|有名なはなし"
)
_COMMENT = re.compile(
    # 感想与好坏评价
    r"期待され(?:る|ます|ている|そう)|期待したい|望まれる|そそる|興奮する|味わえます|劣化しだして|典型的な|仕来り|お決まりの|エセ|正真正銘|感じがする|堪能してください|愛しい|大胆披露"
    r"|もろ見せ"
    r"|汚マンコ|グロマン|汚いオマンコ|いやらしい(?:オ)?マンコ|(?:綺麗な|案外綺麗)[^、。]{0,16}(?:オ)?マンコ|オマンコ[はも][^、。]{0,6}綺麗"
    r"|エロイものだった|綺麗な形|きれいな形|美しい。?$|顔が最高|名器である|ナイスバデ|エロバデ|淫乱[！!]"
    r"|^[^、。]{0,8}美[人女]$|つまらない|格堕ち|新鮮味はない|体は最高|良し[！!]|信憑性に欠ける|信頼しにくい|有り得ない数字"
    r"|(?:素敵|かわいい|可愛い|綺麗です|最高)(?:です)?(?:よ|ね)?[。！!]*$"
    # 给别的读者、编辑、管理员的话
    r"|管理人|確認お願いします|と重複して(?:いる|います)|嫌ならみなさんな|と思いますけど"
)
_EDITOR = re.compile(
    r"ここでは[^。]*(?:採用|流用)|^(?:従って、)?ここでは(?:生年月日を)?$|ここでは(?:ＡＶ|AV)メーカー|^とする。?$"
    r"|尊重し[^。]*(?:採用|とする)|ものを(?:そのまま)?採用|ままを採用"
)
"""编者自己的取舍说明 (同一句里带三围数据的照留, 见 ``_MIXED_FACT``)."""
_RUMOR = re.compile(r"と不倫|不倫したため|デキ婚|ファンの間で指摘|指摘を裏付け|本人(?:確認|確定)|確定済み")
_PRAISE = re.compile(
    r"星屑|愛くるし|心を掴んで離さない|少女の殻|ハートをがっちり|小悪魔的な魅力|天然美人|そっくりさん。?$"
)
_IRONY = re.compile(r"急に[^。]{0,4}巨乳化|逆サバ読み|ハマってAV落ち")
"""看引号里的字: 讽刺常用引号."""
_MIXED_FACT = re.compile(
    r"生まれとすれば|年齢詐称|有り得ない数字|^有り得ない。?$|信憑性に欠ける|典型的な着エロ|YouTuber|YuTuber|別人である"
    r"|アングラな作品|[0-9]月[0-9]+日リリース|サイズ[）)]?[：:]\s*[TＴ]"
)
"""带着事实的混合句: 照留, 不按评论或猜测处理."""
_PARODY = re.compile(r"示談済|食糞|有機生命体|枕営業は当たり前")
"""编出来的恶搞履历的标志词: 只命中一类时只去掉带它的那一句."""
_PARODY_KINDS = (
    re.compile(r"示談(?:済|が成立|金)"),
    re.compile(r"食糞|下痢食"),
    re.compile(r"有機生命体|製造番号"),
    re.compile(r"枕営業は当たり前"),
    # 下面几类单独出现什么也不做 (真人履历里也可能有), 只给上面的标志词作旁证
    re.compile(r"放火|鈍器で"),
    re.compile(r"名誉会長|推奨委員会|元理事|除名処分"),
    re.compile(r"(?:レイプ|輪姦)もされて"),
)
_BRACKETS = r"[【\[（(<＜《■□◆◇●○▼▽★☆※・]*"
_COMMENT_BLOCK = re.compile(
    rf"^[\s　]*{_BRACKETS}[^。、\n【】]{{0,8}}?感想(?:[】\]）)>＞》:：]|[\s　]*$)"
    rf"|^[\s　]*{_BRACKETS}(?:AV|ＡＶ)?ライターコメント|ライターコメント[】\]）)>＞》:：\s　]*$"
    r"|^[\s　]*(?:\d+[\s　]*[:：]?[\s　]*)?名無しさん|^[^。\n]{0,6}ちゃんねる[\s　]*から"
    r"|^[\s　]*(?:ここ|此処)(?:で|に)感想を書"  # 写的人开头自报这是观后感
)
"""这样起头的行 (观后感小标题、宣传式点评、转贴的论坛帖) 到区块末尾都是评论; 句子里提到「感想」的不算."""
_ASIDE = re.compile(r"[（(](?:[^（()）\n]*推定年齢[^（()）\n]*|王道)[）)]")
"""括号里只是推测或评语的: 只去掉括号, 事实照留."""
_GUESS_TAIL = re.compile(r"[＝=][^＝=。]*か[？?]$")
"""事实后面接一句「＝…か？」: 只去掉后半."""
_SPAM = re.compile(r"<a\s+href=|\[url=|\[link=", re.IGNORECASE)
_URL = re.compile(
    r"\s*https?://(?:[!-'*-~]|\([!-'*-~]*\))+(?:\s*[（(][^（()）\n]{0,30}(?:記事|付け|参照|ソース)[^（()）\n]{0,10}[）)])?"
)
"""网址遇到不成对的括号就停; 紧跟着说明出处的括号注记一起去掉."""
_NAMESAKE = re.compile(r"(?:同姓同名|同名)[^。\n]*別人")
_WORD = re.compile(r"\w")
_CONTINUES = ("、", "，", ",")


def parse_minnano_overview(page: Selector) -> str | None:
    """三个区块去掉评论和猜测后的原文, 区块之间空一行; 没有为 ``None``."""
    sections: list[str] = []
    raw: list[str] = []
    for heading in page.xpath('//div[@id="profile-data"]//h4'):
        if "".join(heading.xpath("./text()").getall()).strip() not in SECTIONS:
            continue
        nodes = heading.xpath('./following-sibling::*[1][self::p][contains(@class,"wiki")]//text()').getall()
        raw.append("".join(nodes))
        if lines := cleaned_lines(raw[-1]):
            sections.append("\n".join(lines))
    if _is_parody("\n".join(raw)):
        return None
    return "\n\n".join(sections) or None


def _is_parody(text: str) -> bool:
    """有恶搞标志词, 而且命中两类以上: 整页是编的."""
    return bool(_PARODY.search(text)) and sum(bool(p.search(text)) for p in _PARODY_KINDS) >= 2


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
    if _PARODY.search(sentence):
        return True
    if _MIXED_FACT.search(sentence.strip()):
        return False
    unquoted = _QUOTED.sub("", sentence).strip()
    if _IRONY.search(sentence):
        return True
    return any(p.search(unquoted) for p in (_GUESS, _COMMENT, _EDITOR, _RUMOR, _PRAISE))
