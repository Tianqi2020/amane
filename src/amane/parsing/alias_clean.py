"""演员别名的格式校验与清洗: 把 wiki / 资料站解析出来的垃圾别名挡在入库之前.

别名会反过来替页面作证 (别名撞上别人的名字就把别人的片挂到这位演员名下), 所以脏别名比多一条空别名严重.
本模块是 ``ActorMetadata`` 的 ``aliases`` 校验器的内核, 新抓的页面与库里存着的旧站点快照 (``Actor.raw``) 重新校验时同样经过它,
因此存量靠「重新跑一次演员刮削 (走缓存, 不联网)」清掉, 不写删库迁移.

``clean_actor_alias`` 的规则, 依次:

1. 末尾脚注号 (``田中華恋*1``, ``*2``) 去掉; 整条只有脚注号 (``*1``) 丢弃.
2. 括号不成对: 末尾多出来的右括号去掉, 没闭合的左括号连后面的内容截掉 (``内藤斐奈（ないとうあやな`` -> ``内藤斐奈``);
   中间多出右括号 (``おばさんレンタル」サービス…``, 标题残片) 整条丢弃.
3. wiki 分区标题 / 角色名标注 (「その他作品」「アダルトサイト」「役名」「イメージ」) 不是名字, 含它们的整条丢弃
   (解析层 ``crawlers/actor/sites/sougouwiki.py::split_title_names`` 已先把括号里的真名取出来, 这里是兜底).
4. 占位值 (空、纯符号、纯数字、``不明`` 等, 见 ``parsing/placeholder.py``) 丢弃.
5. 像作品标题 / 角色备注的 (``ママ友喰い無限ループvol.17じゅん``、``タダマンFile23とわ``、``ラグジュTV1727``、含 ``!!`` 或「歳」的长句、
   过长) 丢弃. 这条是启发式: 宁可漏掉也不误删真名, 因此只认带编号的系列标题与明显的句子.
6. (fork, 2026-12-16 按开发库全部别名与 minnano 缓存 2286 行别名核过, 补第 5 条漏掉的):
   名字后跟「」『』里的所属 / 来源 (``井上理香子「フェアリーズ」``) 去掉注记留名字; 带伏字 (〇◯●○)、♀♂、※、…或其余「」『』的丢弃
   (``♀251女子大生か◯ちゃん``、``※女優名勝手に変更するな!``); 方括号不动 (``KAHO[夏帆]`` 里是另一种写法); 末尾单个「?」是真名不明的标记, 丢弃; 名字里有字母之后紧跟编号
   (``あや美人魔女85``、``県立商業科3美術部``; ``2世`` ``2代目`` 与结尾年份除外) 丢弃; 括号组之后还接着五个字以上 (``外川さん(仮)OLちゃん。``,
   括号里是读音的不算) 丢弃, 开头的括号注记 (``（旧）佐藤遥希``) 去掉后重新清洗; 带假名或汉字、去掉末尾读音括号与「・」后超过 ``_MAX_KANJI_NAME`` 字的丢弃 (最长的真名写法约 16 字,
   如「祐天寺ドレミファ千歳可愛衣夏菜子」; 纯假名不按长度算, 那多半是读音或外国人名的片假名写法).

7. (fork, 2026-12-20 按开发库 120 条带括号的别名核过) 名字末尾括号里只是读音 (含汉字或拉丁字母的名字后接假名, 含汉字或假名的名字后接拉丁字母:
   ``神乃るな（かみのるな）``)、职业说明 (``ASUKA (AV女優)``, 百科同名消歧) 或【】里的编辑标记 (``平沢すず【登録重複】``) 时去掉,
   留下名字后重新清洗; 末尾悬着的「-」「、」等去掉; 括号里是「旧名」「デビュー時の名称」「仮」这类说明的去掉; 开头的【】标记 (``【重複】松下紗世``) 去掉. 读音不是别名: 别处单写读音的署名由读音所在页面另列, 与 sougouwiki 标题去读音同一口径.
   假名名字后的假名 (``ゆり（ゆりあ）``)、拉丁字母后的拉丁字母不当读音, 那多半是另一个写法.

8. (fork) 一条里连写了几个名字 (``split_joined_alias``): 括号外的「、」或逗号两边都像名字时拆开 (``滝冬ひかり、巴ひかり``, 维基数据的别名多是「名字、读音」); 「＝」只在两边都有汉字时拆
   (``若菜あゆみ＝椎名綾``), 片假名外国人名里的「＝」是连字符, 不拆. 末尾括号里是另一个艺名的 (``碧しの（篠めぐみ）``、``ERIKA（モカ、MOKA）``) 拆成几条: 括号里只有一段时要三个字以上、
   有汉字、没有片假名 (``果奈（舞ワイフ）`` 是厂牌), 不含类别名与职业说明; 几段并列的本来就是一串名字. 年份 (``高瀬りな（2020）``) 是区分同名的人用的, 不拆. 先拆后清, 见 ``clean_actor_aliases``.

9. (fork) 整条就是职业说明 (``アイドル``)、店铺业种 (``ホテヘル``) 或内置影片类别的日文名 (``イメージビデオ``, 两个字以上) 的丢弃: 资料站把称呼、体裁填进了别名栏,
   留着会让简介里的普通词被当成人名. 只比整条, 名字里含这些词的 (``モデル系あやか``) 不动.

10. (fork) 素人片的出演称呼与连写在一起的作品名丢弃 (整条不要, 夹着的名字分不准, 原值记在纠正记录里): 以「素人」结尾 (``ゆみか素人``)、
   「素人」加一个字母 (``素人Y``)、中间带「#」的 (``個撮ナンパ#ヤリマン黒ギャル``)、超过 ``_MAX_NAME_WITH_GENRE`` 字又含内置影片类别名的
   (``巨尻女子プロレスラー茉実耶``). 「素人」开头接名字的 (``素人みお``) 是别的站照署名列的, 不动. 名字后连着 MGS 素人厂牌名的
   (``羽田莉子ラグジュTV``) 分界明确, 只去掉厂牌名.

12. (fork) 整条是「出所不明」一类说明、写着年龄 (``20years old``)、夹着番号 (``START-315``)、韩文混着假名汉字的丢弃; 末尾括号里是带年份的出处
    (``（S1・2006年）``; 只有年份的是同名区分, 保留)、职业说明或黑话 (``(炉利)``) 时去掉括号.

11. (fork) 带下划线的字母数字串 (``shibuya_akari_``) 是社交账号名, 不是艺名, 丢弃: 资料站把账号填进了别名栏. 不带下划线的 (``@LISA``、``remon.``) 不动.

保留: 单字艺名、``@LISA`` 这类带符号的名字、
``〜2世`` ``〜2代目`` 这类名字里的数字、同名区分的结尾年份 (``高瀬りな2020``, 见 ``handlers/scrape.py::_record_year_namesakes``);
数字在第 5 条只认紧挨「vol / file / # / TV / 発禁」之类系列词的, 第 6 条再认「三个字以上的名字之后紧跟编号」.
"""

import re
import unicodedata
from functools import lru_cache

from ..utils.name_key import match_key
from .actor_name import _EAST_ASIAN_NAME_CHAR, split_outside_brackets
from .genre_canon import load_genres
from .placeholder import is_placeholder

_FOOTNOTE = re.compile(r"\s*[*＊]\s*[0-9０-９]+\s*$")
_OPENERS = {"(": ")", "（": "）", "[": "]", "［": "］", "【": "】", "「": "」", "『": "』"}
_CLOSERS = {v: k for k, v in _OPENERS.items()}
#: wiki 分区标题与角色名标注: 括号里是别人 (角色) 或另一组名字, 不是这位演员的别名.
SECTION_LABELS: tuple[str, ...] = ("その他作品", "アダルトサイト", "役名", "同音異字", "異体字", "その他")
_SECTION_EXACT = frozenset({"イメージ", "出演作品", "出演作"})
_IMAGE_LABEL = ("イメージ（", "イメージ(")
_TITLE_LIKE = re.compile(
    r"(?:vol\.?|file|no\.|#|発禁|ＴＶ|TV)\s*[0-9０-９]|[0-9０-９]+(?:歳|発目|号|話)|レーベル|[!！?？]{2}|\([0-9０-９]+\)",
    re.IGNORECASE,
)
_MAX_ALIAS_LENGTH = 30
#: 同名区分年份的别名 ``名字(2013)`` / ``名字（2013）``: 年份括号不当成作品标题里的 ``(数字)``.
_YEAR_SUFFIX = re.compile(r"[（(]\s*(?:19|20)\d{2}\s*[）)]\s*$")
# (fork) 第 6 条
_ANNOTATION_TAIL = re.compile(r"^(?P<head>.+?)\s*[「『][^「」『』]*[」』]$")
_LEADING_GROUP = re.compile(r"^[（(][^（）()]*[）)]\s*(?P<rest>.+)$")
# minnano 等解析时先做 NFKC, 「…」会变成「...」.
_TITLE_MARKS = re.compile(r"[〇◯●○♀♂※…「」『』]|\.{3}")
_READING_TAIL = re.compile(r"\s*[（(][^（）()]*[）)]\s*$")
# 占有量词: 数字串不回退, ``相川みゆ12世`` 不会被拆成「相川みゆ1」+「2世」.
_EMBEDDED_NUMBER = re.compile(r"[^\W\d_]{3,}(?P<num>[0-9０-９]++)(?!世|代目)")
_YEAR = re.compile(r"(?:19|20|１９|２０)[0-9０-９]{2}")
_TEXT_AFTER_GROUP = re.compile(r"[（(](?P<inner>[^（）()]*)[）)](?P<after>[^（）()]+)$")
_READING_ONLY = re.compile(r"[\u3040-\u30ffー\uff66-\uff9d\s/／・]*|[A-Za-z\s.'\-/／]*")
_KANA_ONLY = re.compile(r"[\u3040-\u30ffー\uff66-\uff9d\s/／]*")
_MAX_KANJI_NAME = 16
# (fork) 第 7 条
_DANGLING_PUNCT = re.compile(r"^(?P<head>.*[^\s\-‐－–—,，、])\s*[\-‐－–—,，、]+$")
_EDITOR_TAIL = re.compile(r"^(?P<head>.+?)\s*【[^【】]*】$")
_TAIL_GROUP = re.compile(r"^(?P<head>[^（）()]+?)\s*[（(]\s*(?P<inner>[^（）()]+?)\s*[）)]$")
_DESCRIPTOR = re.compile(
    r"(?:AV|セクシー|グラビア|元|黒|白)?(?:女優|タレント|アイドル|モデル|歌手|声優|ストリッパー|ギャル|グラドル|コスプレイヤー|インフルエンサー|配信者)"
    r"|ホテヘル|デリヘル|ピンサロ|イメクラ|キャバクラ|(?:ソープ|ヘルス|風俗|キャバ)嬢"
)
_DESCRIPTOR_WORD = re.compile(r"女優|タレント|アイドル|モデル|歌手|声優|現役|新人|名義|名称|旧名|別名|本名|芸名|表記")
_HAN = re.compile(r"[\u3005\u3400-\u4dbf\u4e00-\u9fff\uf900-\ufaff]")
_LATIN_ONLY = re.compile(r"[A-Za-z][A-Za-z\s.'\-/／]*")
_LATIN_NAME = re.compile(r"@?[A-Za-z][A-Za-z0-9\s.'\-@]*")
_NOTE_GROUP = re.compile(
    r"^(?P<head>[^（）()\[\]［］]+?)\s*[（(\[［]"
    r"(?:\s*仮名?\s*|[^（）()\[\]［］]*(?:名称|名義|旧名|別名|本名|芸名|表記))[）)\]］]$"
)
_LEADING_EDITOR = re.compile(r"^【[^【】]*】\s*(?P<rest>.+)$")
# (fork) 第 8 条
_EDITOR_MARK = re.compile(r"【[^【】]*】")
_LIST_SEPARATOR = re.compile("[、，,]")
_EQUALS = re.compile("[＝=]")
_KATAKANA = re.compile(r"[\u30a1-\u30fa\uff66-\uff9d]")
_MIN_BRACKETED_NAME = 3
# (fork) 第 10 条
_AMATEUR_CREDIT = re.compile(r".+素人|素人[A-Za-z]")
_INNER_HASH = re.compile(r"\S#\S")
_MAX_NAME_WITH_GENRE = 12
_AMATEUR_LABEL = re.compile(r"\s*(?:ラグジュ|シロウト|ナンパ|ドキュメン)[TＴ][VＶ]", re.IGNORECASE)
# (fork) 第 11 条
_ACCOUNT_NAME = re.compile(r"(?=.*_)@?[A-Za-z0-9_.]+")
# (fork) 第 12 条: 资料站填进别名栏的说明与别的东西
_UNKNOWN_ONLY = re.compile(r"(?:出所|出典|詳細|名前|氏名|本名|名義)?不明")
_AGE_WORDS = re.compile(r"[0-9]\s*years?\s*old", re.IGNORECASE)
_PRODUCT_CODE = re.compile(r"(?<![A-Za-z])[A-Za-z]{2,6}-[0-9]{2,5}(?![0-9])")
_HANGUL = re.compile(r"[\u1100-\u11ff\uac00-\ud7a3]")
_KANA_OR_HAN = re.compile(r"[\u3041-\u30fa\u3400-\u4dbf\u4e00-\u9fff]")
#: 括号里带年份又带别的字 (``（S1・2006年）``) 是出处注记; 只有年份的是同名区分, 保留.
_DATED_NOTE = re.compile(r"(?:19|20)[0-9]{2}\s*年|[^0-9\s].*(?:19|20)[0-9]{2}|(?:19|20)[0-9]{2}.*[^0-9\s年]")
_SLANG_TAGS = frozenset({"炉利"})
# (fork) 第 9 条: 一个字的类别名 (``妹``) 与艺名撞上的可能大, 不比
_MIN_COMMON_WORD = 2


def _balance(text: str) -> str:
    """去掉末尾多余的右括号; 没闭合的左括号连后面的内容截掉; 中间多出的右括号返回空串 (整条丢弃)."""
    stack: list[tuple[str, int]] = []
    drop: set[int] = set()
    for i, ch in enumerate(text):
        if ch in _OPENERS:
            stack.append((ch, i))
        elif ch in _CLOSERS:
            if stack and _OPENERS[stack[-1][0]] == ch:
                stack.pop()
            else:
                drop.add(i)
    if stack:
        text = text[: stack[0][1]]
        drop = {i for i in drop if i < len(text)}
    kept = text
    for i in sorted(drop, reverse=True):
        if text[i + 1 :].strip(" ）)］]】」』"):
            return ""
        kept = kept[:i] + kept[i + 1 :]
    return kept.strip()


def has_section_label(value: str) -> bool:
    """名字里带 wiki 分区标题 / 角色名标注."""
    text = value.strip()
    return text in _SECTION_EXACT or text.startswith(_IMAGE_LABEL) or any(label in text for label in SECTION_LABELS)


RULE_FOOTNOTE = "1 脚注号"
RULE_BRACKETS = "2 括号不成对"
RULE_SECTION = "3 分区标题"
RULE_PLACEHOLDER = "4 占位值"
RULE_TITLE = "5 作品标题"
RULE_ANNOTATION = "6 注记"
RULE_TITLE_MARKS = "6 作品名 / 伏字 / 留言"
RULE_BRACKET_NOTE = "7 读音 / 说明 / 编辑标记"
RULE_JOINED = "8 几个名字连写"
RULE_COMMON_WORD = "9 普通词"
RULE_CREDIT = "10 出演称呼 / 连写的作品名"
RULE_ACCOUNT = "11 网络账号名"
RULE_NOTE_JUNK = "12 说明 / 番号 / 混入别的文字"
#: (fork) 只改写、不丢名字的规则: 哪个站都没列过的别名行也按它们改写 (``handlers/actor_alias_clean.py::plan_alias_cleaning``).
REWRITE_RULES = frozenset({RULE_FOOTNOTE, RULE_BRACKETS, RULE_BRACKET_NOTE, RULE_JOINED})
#: 规则名: 写进 ``actor_corrections`` 的依据 (``handlers/actor_alias_clean.py``), 与模块说明里的编号一致.


def clean_actor_alias(value: str) -> str | None:
    """一条别名 → 清洗后的别名; 判为垃圾时 ``None``. 幂等."""
    return _clean(value, [])


def split_joined_alias(value: str) -> list[str]:
    """(fork) 第 8 条: 连写的几个名字拆开; 不是连写时原样一条. 开头结尾的【】标记不影响判断, 留给清洗去掉."""
    parts = [part.strip() for part in split_outside_brackets(value, _LIST_SEPARATOR)]
    if len(parts) < 2 or not all(_looks_like_name(part) for part in parts):
        parts = [value]
    out: list[str] = []
    for part in parts:
        halves = [half.strip() for half in split_outside_brackets(part, _EQUALS)]
        joined = len(halves) > 1 and all(_looks_like_name(half) and _HAN.search(half) for half in halves)
        out.extend(halves if joined else _split_bracketed_names(part))
    return out


def _split_bracketed_names(text: str) -> list[str]:
    """(fork) 第 8 条: ``名字（另一个艺名）`` → 括号外的名字与括号里的各个名字; 括号里不像名字的原样一条."""
    match = _TAIL_GROUP.match(text)
    if match is None or not _looks_like_credit_name(match.group("head")):
        return [text]
    head, inner = match.group("head").strip(), match.group("inner")
    names = [name.strip() for name in _LIST_SEPARATOR.split(inner)]
    if len(names) > 1:
        fits = all(_looks_like_credit_name(name) for name in names)
    else:
        fits = len(inner) >= _MIN_BRACKETED_NAME and _looks_like_name(inner) and _HAN.search(inner) is not None
        fits = fits and _KATAKANA.search(inner) is None
    noted = any(_DESCRIPTOR_WORD.search(name) or _has_genre_word(name) or has_section_label(name) for name in names)
    return [head, *names] if fits and not noted else [text]


def _looks_like_credit_name(text: str) -> bool:
    """两个字以上的汉字 / 假名名字, 或拉丁字母名字."""
    return _looks_like_name(text) or (len(text) >= 2 and _LATIN_ONLY.fullmatch(text) is not None)


def strip_editor_marks(name: str) -> str:
    """(fork) 去掉名字里的【】编辑标记 (``平沢すず【登録重複】``); 整条只有标记时返回空串."""
    return _EDITOR_MARK.sub("", name).strip()


def tidy_page_name(name: str) -> str:
    """(fork) 页面主名去掉【】编辑标记与末尾悬着的标点 (``一条みお-``); 整条只有标记时原样返回."""
    text = strip_editor_marks(name)
    match = _DANGLING_PUNCT.match(text)
    return (match.group("head").strip() if match else text) or name


def _looks_like_name(part: str) -> bool:
    """拆出来的一段能不能独立当名字: 去掉【】标记后两个字以上、含汉字或假名、没有数字."""
    text = strip_editor_marks(part)
    return len(text) >= 2 and _EAST_ASIAN_NAME_CHAR.search(text) is not None and not any(ch.isdigit() for ch in text)


def clean_actor_aliases(value: str) -> list[str]:
    """(fork) 页面给的一个名字 -> 可以写进别名的写法: 连写的先拆, 每段按 ``clean_actor_alias`` 清洗, 判为垃圾的不要."""
    cleaned = [name for part in split_joined_alias(value) if (name := clean_actor_alias(part))]
    # 去掉末尾的编辑标记或标点之后才看得出括号里是另一个名字 (``花野麗（星野麗）-``): 再拆一次
    return list(dict.fromkeys(part for name in cleaned for part in split_joined_alias(name)))


def explain_actor_alias(value: str) -> tuple[str | None, str | None]:
    """(fork) 清洗结果与依据: ``(清洗后的别名或 None, 规则名)``; 原样保留时规则名为 ``None``. 几条规则先后起作用时用「；」连起来."""
    rules: list[str] = []
    cleaned = _clean(value, rules)
    if cleaned == value.strip():  # 只差首尾空白不算清洗 (别名行写入时本来就去掉)
        return cleaned, None
    return cleaned, "；".join(dict.fromkeys(rules))


def _clean(value: str, rules: list[str]) -> str | None:
    text = value.strip()
    while (stripped := _FOOTNOTE.sub("", text)) != text:
        text = stripped
        rules.append(RULE_FOOTNOTE)
    # (fork) 第 6 条: 名字后的「」注记、开头的括号注记 (``（旧）佐藤遥希``) 去掉, 剩下的整条重新清洗 (幂等: 下次进来就没有注记了)
    if (annotated := _ANNOTATION_TAIL.match(text)) is not None:
        rules.append(RULE_ANNOTATION)
        return _clean(annotated.group("head"), rules)
    if (leading := _LEADING_GROUP.match(text)) is not None:
        rules.append(RULE_ANNOTATION)
        return _clean(leading.group("rest"), rules)
    if has_section_label(text):
        rules.append(RULE_SECTION)
        return None
    if (head := _bracket_note_head(text)) is not None:  # (fork) 第 7 条
        rules.append(RULE_BRACKET_NOTE)
        return _clean(head, rules)
    if (balanced := _balance(text)) != text:
        rules.append(RULE_BRACKETS)
        text = balanced
    if not text or is_placeholder(text) or text.isdigit():
        rules.append(RULE_PLACEHOLDER)
        return None
    if len(text) > _MAX_ALIAS_LENGTH or _TITLE_LIKE.search(_YEAR_SUFFIX.sub("", text)):
        rules.append(RULE_TITLE)
        return None
    if _is_note_junk(text):  # (fork) 第 12 条
        rules.append(RULE_NOTE_JUNK)
        return None
    if _looks_like_title(text):
        rules.append(RULE_TITLE_MARKS)
        return None
    if is_common_word(text):  # (fork) 第 9 条
        rules.append(RULE_COMMON_WORD)
        return None
    if (label := _AMATEUR_LABEL.search(text)) is not None:  # (fork) 第 10 条: 名字后连着厂牌名
        rules.append(RULE_CREDIT)
        head = text[: label.start()]
        return _clean(head, rules) if label.end() == len(text) and _looks_like_name(head) else None
    if _is_credit(text):  # (fork) 第 10 条
        rules.append(RULE_CREDIT)
        return None
    if _ACCOUNT_NAME.fullmatch(unicodedata.normalize("NFKC", text)):  # (fork) 第 11 条
        rules.append(RULE_ACCOUNT)
        return None
    return text


def _is_note_junk(text: str) -> bool:
    """(fork) 第 12 条: 「不明」一类说明、年龄、夹着番号的、韩文混着假名汉字的."""
    plain = unicodedata.normalize("NFKC", text)
    if _UNKNOWN_ONLY.fullmatch(plain) or _AGE_WORDS.search(plain) or _PRODUCT_CODE.search(plain):
        return True
    return _HANGUL.search(plain) is not None and _KANA_OR_HAN.search(plain) is not None


def _is_descriptor(text: str) -> bool:
    return _DESCRIPTOR.fullmatch(unicodedata.normalize("NFKC", text).replace(" ", "")) is not None


@lru_cache(maxsize=1)
def _genre_words() -> frozenset[str]:
    """内置影片类别的日文名 (用「・」并列的再拆开各算一个) 的比对键."""
    names = {word.strip() for genre in load_genres() for word in (genre.ja, *genre.ja.split("・"))}
    return frozenset(match_key(n) for n in names if len(n) >= _MIN_COMMON_WORD and _EAST_ASIAN_NAME_CHAR.search(n))


def is_common_word(text: str) -> bool:
    """(fork) 第 9 条: 整条就是职业说明、店铺业种或影片类别名."""
    return _is_descriptor(text) or match_key(text) in _genre_words()


def _is_credit(text: str) -> bool:
    """(fork) 第 10 条: 素人片的出演称呼、连写在一起的作品名."""
    plain = unicodedata.normalize("NFKC", text)
    if _AMATEUR_CREDIT.fullmatch(plain) or _INNER_HASH.search(plain):
        return True
    return len(match_key(plain)) > _MAX_NAME_WITH_GENRE and _has_genre_word(plain)


def _has_genre_word(text: str) -> bool:
    """(fork) 含内置影片类别名. 两三个假名的类别名 (キス / レズ) 会撞上片假名写的外国人名, 只比含汉字或四个字以上的."""
    key = match_key(text)
    return any(word in key for word in _genre_words() if len(word) >= 4 or _HAN.search(word))


def _bracket_note_head(text: str) -> str | None:
    """(fork) 第 7 条: 末尾悬着的标点、【】编辑标记、只是读音或职业说明的末尾括号去掉后的名字; 都不是时 ``None``."""
    if (leading := _LEADING_EDITOR.match(text)) is not None:
        return leading.group("rest").strip()
    for pattern in (_DANGLING_PUNCT, _EDITOR_TAIL, _NOTE_GROUP):
        if (match := pattern.match(text)) is not None:
            return match.group("head").strip()
    match = _TAIL_GROUP.match(text)
    if match is None:
        return None
    head, inner = match.group("head").strip(), match.group("inner")
    if _is_descriptor(inner) or inner in _SLANG_TAGS:
        return head
    if _DATED_NOTE.search(unicodedata.normalize("NFKC", inner)):
        return head  # 第 12 条
    latin_head = _LATIN_NAME.fullmatch(unicodedata.normalize("NFKC", head)) is not None
    if _KANA_ONLY.fullmatch(inner) and (_HAN.search(head) or latin_head):
        return head  # 汉字 / 拉丁字母名字后的假名读音
    if _LATIN_ONLY.fullmatch(inner) and _EAST_ASIAN_NAME_CHAR.search(head):
        return head  # 假名 / 汉字名字后的罗马字
    return None


def _split_top_level_slash(text: str) -> list[str]:
    """按括号外的「/」切段 (括号里的「/」不切: ``星野(果奈(舞ワイフ)/Hoshino Kana)`` 是一整条残片)."""
    parts: list[str] = []
    depth = 0
    begin = 0
    for i, ch in enumerate(text):
        if ch in _OPENERS:
            depth += 1
        elif ch in _CLOSERS:
            depth = max(0, depth - 1)
        elif ch in "/／" and depth == 0:
            parts.append(text[begin:i])
            begin = i + 1
    parts.append(text[begin:])
    return parts


def _looks_like_title(text: str) -> bool:
    """(fork) 第 6 条: 作品标题、出演称呼、伏字名、编辑留言."""
    if _TITLE_MARKS.search(text) or (len(text) > 1 and text[-1] in "?？"):
        return True
    after = _TEXT_AFTER_GROUP.search(text)
    if (
        after is not None
        and len(after.group("after").strip()) >= 5
        and not _READING_ONLY.fullmatch(after.group("inner"))
    ):
        return True  # 括号组之后还接着正文 (``外川さん(仮)OLちゃん。``); 括号里是读音、后面只是短名字的不算
    # 「名字(读音) / 罗马字」按「/」切段: 每段各自去掉末尾读音括号, 计算长度时不算纯拉丁字母的段 (罗马字写法不是名字长度的一部分).
    segments = []
    for part in _split_top_level_slash(text):
        while (stripped := _READING_TAIL.sub("", part)) != part:
            part = stripped
        segments.append(re.sub(r"[・\s]", "", part))
    core = "".join(segments)
    if not _EAST_ASIAN_NAME_CHAR.search(core):
        return False
    core = "".join(seg for seg in segments if _EAST_ASIAN_NAME_CHAR.search(seg)) or core
    for match in _EMBEDDED_NUMBER.finditer(core):
        if match.end() == len(core) and _YEAR.fullmatch(match.group("num")):
            continue  # 同名区分的结尾年份 (``高瀬りな2020``)
        return True
    return not _KANA_ONLY.fullmatch(core) and len(core) > _MAX_KANJI_NAME
