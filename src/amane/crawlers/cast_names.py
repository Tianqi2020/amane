"""(fork) 来源「出演者」栏 / 共演候选的名字清洗 (台账 Q213, 第二版): 去掉备注, 把连写的几个人拆开, 括号按种类处理.

sougouwiki 的作品行里, 名字旁常带编辑备注: 「(3人目)」「2人目」「宮野ゆかなほか計9名」「平清香(黄9番)ほか」「はるのるみ(青8番)」「(同僚)」,
也有用「・」把两个人连在一起写的 (「日高結愛・西尾れむ」). 照原样当名字会在共演待审里出现一堆不是人名的条目, 连写的真名也进不了名单.

规则 (统一在这里, ``parse_cast_name`` 带明细, ``clean_cast_names`` 只要名字):

- 括号 (全角 / 半角 / 方括号, 可嵌套, 由内向外):
  - 同名区分的年份 ``佐々木玲奈(2013)`` 保留;
  - 备注: 含数字 / 「番」/ 颜色字 / 「N人目」/ 役职词 (同僚 上司 妻 ...)、没有任何文字、或与括号前名字的姓相同 (``小西みか(小西)``) -> 连括号去掉;
  - 整个名字都写在括号里、括号前没有名字 (``(相葉菜乃花)``): 括号里像完整人名 (有汉字; 带假名 3 字以上, 全汉字 4 字以上, 3 个汉字的在库里是演员 / 别名也算) 就当名字用 (不在库里的 3 汉字丢掉并记日志); 只有名 (``(るみ)``) 照旧丢掉;
  - 括号前 3 个字以上、括号前与括号里在库里是**同一个实体**、括号里的人没有在同片名单里另外列出 -> 括号原样保留成「现名（旧名）」, 交给 ``split_actor_aliases`` 当别名处理.
    对上不同实体、只有一边在库里、括号前是 2 字以内的短名、同片名单另外列了括号里的人, 都不当别名 (别名写入不查冲突, 会触发 RELINK). 预演 (开发库缓存的 627 页 sougouwiki) 显示这类括号几乎都是役名 (``谷原綾香(惣流・アスカ・ラングレー)``、``宮本菜々花(川口さくら)``);
  - 其余 -> 去掉括号, 记进 ``dropped`` 供日志;
  - 括号里只有 ``TS`` / ``ニューハーフ`` / ``男の娘`` 这几个性别标记的保留 (``れおな[TS]``), 其余字母 (``(OL)`` ``(AI)``) 按役名丢掉.
  DMM 系来源的「现名（旧名）」本来就是别名写法, 由 ``split_actor_aliases`` / ``costar_display_name`` 处理.
- 「※順不同」「※敬称略」这类以「※」开头的编辑备注连同后面的文字去掉 (括号里只有役名的无名角色因此整个丢掉);
- 「N人目」「N組目」(连同冒号; 后面只跟「妹」「新人」这类称呼的整段) 、人数说明「ほか計N組N名」「他N組N名」「計N組」「N組N名」「ほか総集編N名」「＋N名」(``HEADCOUNT_NOTE``,
  数字全角半角、汉数字、「？」都算)、结尾的「ほか」「他多数」去掉 (结尾单独一个「他」不删).
- 「・」「、」「／」连写: 拆开后**每一段**都对得上库里已有演员 / 这一片的名单, 或每一段都像完整的日本人名 (含汉字或平假名、至少 2 个字、没有字母数字、
  不是纯片假名) 才拆; 外国人名 (``ミア・カリファ``、``リリー・ハート``)、``A・Hさん``、``メロディー・雛・マークス`` 都不拆.
- 去完什么都不剩、或只剩数字的丢掉.
"""

from __future__ import annotations

import re
import unicodedata
from collections.abc import Generator, Iterable, Mapping
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from itertools import batched
from types import MappingProxyType

import structlog

from ..observability import get_task_id
from ..parsing.actor_name import split_outside_brackets
from ..utils.name_key import match_key

__all__ = [
    "HEADCOUNT_NOTE",
    "CastName",
    "cast_roster_scope",
    "clean_cast_names",
    "costar_display_name",
    "has_cast_note",
    "looks_like_person_name",
    "parse_cast_name",
    "split_role_labels",
    "stored_cast_names",
]

_ROSTER: ContextVar[Mapping[str, frozenset[int]]] = ContextVar("amane_cast_roster", default=MappingProxyType({}))
"""库里已有演员名 / 别名的比对键 (``name_key.match_key``) -> 对应的演员实体 id; 由处理器在刮削前绑定."""


@contextmanager
def cast_roster_scope(keys: Iterable[str] | Mapping[str, frozenset[int]]) -> Generator[None]:
    """块内 (含其中创建的任务) 「・」连写按这份名单决定拆不拆; ``keys`` 是已有演员名 / 别名的比对键.

    给映射 (比对键 -> 实体 id) 时, 「现名（旧名）」括号才有可能保留 (要现名与旧名在库里是同一个实体); 只给键就没有实体信息, 括号一律不当别名.
    """
    token = _ROSTER.set(keys if isinstance(keys, Mapping) else dict.fromkeys(keys, frozenset()))
    try:
        yield
    finally:
        _ROSTER.reset(token)


_BRACKET = re.compile(r"[（(\[［【][^（()）\[\]［］【】]*[）)\]］】]")
_NOTE_BODY = re.compile(
    r"^(?:[0-9０-９一二三四五六七八九十]+人目.*|\S{0,2}[0-9０-９]+番|同僚|同期|友人|[0-9０-９]+)$",
)
_KEEP_MARKS = frozenset({"TS", "ニューハーフ", "男の娘"})  # 同 actor_merge.PROTECTED_MARKS (这里不能反向引用)
_BRACKET_TAIL = re.compile(r"\s*[（(][^（()）]*[）)]$")
_WIKI_LINK = re.compile(r"\[([^\[\]]+)\]")
_EDITOR_NOTE = re.compile(r"\s*※.*$", re.DOTALL)
"""以「※」开头的编辑备注 (※順不同、※敬称略) 一直到结尾: 不是名字的一部分."""
_NUM = r"[0-9０-９一二三四五六七八九十百数?？]"
_COUNT = re.compile(rf"{_NUM}+[人組]目\s*[：:]?")
"""(fork, Q323) 名字前后的出场次序标记「N人目」「N組目」(「N組目：」)."""
HEADCOUNT_NOTE = re.compile(
    rf"[\s　]*(?:"
    rf"(?:ほか|他)\s*(?:計\s*{_NUM}*\s*(?:組(?:\s*{_NUM}*\s*[名人])?|[名人])"
    rf"|(?:総集編|作品集|エキストラ)\s*{_NUM}*\s*[名人]|(?:姉弟|姉妹|母娘|夫婦)?{_NUM}+\s*(?:組(?:\s*{_NUM}+\s*[名人])?|[名人]))"
    rf"|[計全]\s*{_NUM}+\s*(?:組(?:\s*{_NUM}+\s*[名人])?|[名人])"
    rf"|{_NUM}+\s*組\s*{_NUM}+\s*[名人]"
    rf"|(?:本編\s*{_NUM}+\s*名)?[+＋]\s*(?:(?:総集編|作品集)\s*)?{_NUM}+\s*名"
    rf")(?!の|{_NUM})"
)
"""(fork, Q323) 名单里附的人数说明 (「ほか計2組8名」「他3名」「計10組」「3組6名」「ほか総集編12名」「＋36名」): 不是名字; 出现在哪里都去掉.
后面接「の」的是一句说明的一部分 (「他2名の乱交映像：名字」), 不在这里动, 由角色标签拆分处理."""
_ORDER_NOTE = re.compile(r"[\s　]*[（(「]?出演順(?:不同|[A-Za-zＡ-Ｚａ-ｚ]+)?[）)」]?")
"""(fork, Q310) 素人百科在名单后面附的「出演順」(后面还可能跟 不同 / FIX / X, 或带括号、引号): 说的是名单顺序, 不是名字的一部分."""
_APPEARS_TAIL = re.compile(r"(?:(?<=[^\s　]{2})(?:も)?出演|[+＋]総集編出演者)$")
"""(fork, Q310) 「某某出演」「某某も出演」结尾的说明."""
_UNCONFIRMED = re.compile(r"出演者?要確認")
_TAIL = re.compile(r"\s*(?:ほか|他)\s*(?:計?\s*[0-9０-９]+\s*[名人]|多数)$|ほか$")
# 结尾单独一个「他」不删: 可能是名字的一部分; 只有「他N名」「他多数」「ほか」才是备注
_SEPARATORS = "・･、，,／/"
_SEPARATOR_RE = re.compile(f"[{re.escape(_SEPARATORS)}]")
_TRAILING_BRACKET = re.compile(r"^(?P<head>.+?)\s*[（(](?P<body>[^（()）]*)[）)]$")
_YEAR = re.compile(r"^(?:19|20)\d{2}$")
_COLORS = frozenset("赤青黄緑白黒紫桃橙")
_ROLE_WORDS = (
    "同僚",
    "上司",
    "部下",
    "先輩",
    "後輩",
    "妻",
    "夫",
    "母",
    "娘",
    "姉",
    "妹",
    "客",
    "店員",
    "社員",
    "教師",
    "生徒",
    "看護師",
    "友人",
    "同期",
)
_ORDER_ROLE = re.compile(
    rf"[\s　・、，,／/]*{_NUM}+[人組]目\s*[：:]?\s*(?:{'|'.join((*_ROLE_WORDS, '新人'))})(?=$|[\s　・、，,／/])"
)
"""(fork, Q323) 次序标记后面只是称呼 (「2組目妹」「2組目新人」): 整段不是名字."""
_PERSON_CHARS = re.compile(r"^[\u3040-\u309f\u30a0-\u30ff\u3400-\u4dbf\u4e00-\u9fffー々]+$")
_KANJI = re.compile(r"[\u3400-\u4dbf\u4e00-\u9fff]")
_KATAKANA = re.compile(r"[\u30a1-\u30fa\u30fc]")
_HIRAGANA = re.compile(r"[\u3040-\u309f]")

logger = structlog.get_logger(__name__)
_LOG_ONCE_LIMIT = 4096
_logged: set[tuple[int, str]] = set()  # (fork, Q492) 这些 (任务, 原名) 已经记过


def _first_in_task(raw: str) -> bool:
    """(fork, Q492) 同一个任务里同一个原名只记一次日志: 清洗在多处反复调用, 一个任务能记几千条一样的. 不在任务里时照记."""
    task_id = get_task_id()
    if task_id is None:
        return True
    if (task_id, raw) in _logged:
        return False
    if len(_logged) >= _LOG_ONCE_LIMIT:
        _logged.clear()
    _logged.add((task_id, raw))
    return True


@dataclass(frozen=True)
class CastName:
    """清洗出的一个名字; ``dropped`` 是被去掉的括号内容 (役名等)."""

    name: str
    dropped: tuple[str, ...] = ()


def _fold(text: str) -> str:
    return unicodedata.normalize("NFKC", text).strip()


def _surname_note(head: str, body: str) -> bool:
    """括号里是括号前名字的姓 (``小西みか(小西)``): 是役名 / 略称, 不是别名."""
    h, b = _fold(head), _fold(body)
    return bool(b) and len(b) < len(h) and h.startswith(b)


def _is_note(body: str, head: str = "") -> bool:
    text = _fold(body)
    if not any(ch.isalnum() for ch in text) or _NOTE_BODY.match(text):
        return True
    if any(ch.isdigit() for ch in text) or "番" in text or "人目" in text:
        return True
    if len(text) <= 2 and text and all(ch in _COLORS for ch in text):
        return True
    if any(word in text for word in _ROLE_WORDS):
        return True
    return bool(head) and _surname_note(head, text)


_ROLE_LABEL = re.compile(
    r"(?:^|(?<=[:：\s])|[\s、,，＋+＆&・]+)(?P<label>[^\s:：／/（）()\[\]［］【】、,，＋+＆&・]{1,10})(?:[（(][^（）()]*[）)])?[:：]\s*"
)
_ALIAS_LABEL = re.compile(r"(?:^|[\s、,，]+)(?:旧名|旧芸名|別名義|別名)[:：]\s*(?P<alias>[^\s:：／/（）()、,，＋+]+)")
_SLASH = re.compile(r"[／/]")
_NOT_CAST_LABELS = frozenset({"監督", "男優"})
"""这些标签后面写的不是出演者, 整段连人丢掉."""
_ROLE_TAIL = re.compile(r"(?:\s+(?:監督|男優|順不同|DISC(?:\s*[A-Z0-9])?))+$")
_NOT_PERSON = re.compile(
    r"全員|不明|順不同|監督|男優|おまけ|総集編|エキストラ|レズ|DISC\s*[A-Z0-9]?|.{0,8}?[0-9０-９]+\s*[名人]"
    r"|[0-9０-９]+(?:\s*[〜～~\-]\s*[0-9０-９]+)?\s*[^0-9０-９\s]{0,3}目"
)
"""角色标签拆开后不是人名的段."""


def split_role_labels(text: str) -> str:
    """(fork) 「名字　妻：名字」「甲、妻：名字」「甲＋総集編：名字」这类角色标签去掉, 标签处换成「／」(两边都是名字).
    「旧名：」「別名：」后面的是同一个人: 写成括号别名, 不拆成第二个人. 没有冒号的原样."""
    if ":" not in text and "：" not in text:
        return text
    out: list[str] = []
    for segment in split_outside_brackets(text, _SLASH):
        alias = _ALIAS_LABEL.search(segment)
        if alias is not None:
            head, tail = segment[: alias.start()].rstrip(), segment[alias.end() :]
            if head:
                segment = f"{head}（{alias['alias']}）{tail}"
            elif out:
                out[-1] = f"{out[-1]}（{alias['alias']}）"
                segment = tail
        first, *labelled = _ROLE_LABEL.split(segment)  # [标签前, 标签, 标签后, ...]
        kept = [first, *(after for label, after in batched(labelled, 2, strict=True) if label not in _NOT_CAST_LABELS)]
        for piece in _SLASH.split("／".join(kept)):
            piece = _ROLE_TAIL.sub("", piece.strip(" \t\u3000:："))
            if piece and not _NOT_PERSON.fullmatch(piece):
                out.append(piece)
    return "／".join(out)


def looks_like_person_name(part: str) -> bool:
    """像一个完整的日本人名: 只有汉字 / 假名, 至少 2 个字, 含汉字或平假名 (纯片假名多半是外国人名), 没有字母数字."""
    text = part.strip()
    return (
        len(text) >= 2
        and _PERSON_CHARS.match(text) is not None
        and (_KANJI.search(text) is not None or _HIRAGANA.search(text) is not None)
    )


_NOT_A_NAME = re.compile(
    r"(?:さん|ちゃん|くん|君|先生|相手|広報|役|ママ|店員|社員|奥様|女優|嬢|氏)$|削除|依頼|対応|勤務|不明|出演|予定|募集|企画|会社|学校|病院"
)


class _Names:
    """一次清洗用到的名单: 库里已有演员 (比对键 -> 实体 id, 不复制) 与同片 / 同页名单里的别的名字."""

    def __init__(self, library: Mapping[str, frozenset[int]], known: frozenset[str]) -> None:
        self.library = library
        self.known = known

    def has(self, key: str) -> bool:
        """库里有、或同片名单里另外列了 (拆「・」连写用)."""
        return key in self.library or key in self.known

    def same_entity(self, head: str, body: str) -> bool:
        """现名与旧名在库里是同一个实体 (各自只对上一个实体, 且是同一个)."""
        a, b = self.library.get(match_key(head), frozenset()), self.library.get(match_key(body), frozenset())
        return len(a) == 1 and a == b


def _full_name_like(body: str, *, in_library: bool = False) -> bool:
    """括号里像完整人名 (``相葉菜乃花``): 只有汉字 / 假名 (无「・」)、含汉字; 带假名的至少 3 个字, 全是汉字的至少 4 个字 (3 个汉字多半只是姓);
    以「さん」「役」「相手」等结尾的是称呼 / 役职, 不算. ``in_library``: 括号里的名字在库里是演员 / 别名, 3 个汉字也算."""
    text = _fold(body)
    if "・" in text or _NOT_A_NAME.search(text) or not looks_like_person_name(text) or _KANJI.search(text) is None:
        return False
    return len(text) >= (3 if in_library or _HIRAGANA.search(text) or _KATAKANA.search(text) else 4)


def _resolve_brackets(text: str, names: _Names) -> tuple[str, list[str]]:
    """括号按规则处理 (见模块说明); 返回 (处理后的文本, 被丢掉的括号内容). 嵌套的由内向外."""
    dropped: list[str] = []
    while True:
        changed = False

        def repl(match: re.Match[str], text: str = text) -> str:
            nonlocal changed
            body = match.group(0)[1:-1].strip()
            head = text[: match.start()].strip()
            if head and head[-1] in _SEPARATORS:
                head = ""  # 「紺野ひかる・(百永さりな)」: 括号是连写的第二个人, 不是前一个人的别名
            if head and (_YEAR.match(_fold(body)) or body in _KEEP_MARKS):
                return match.group(0)  # 同名区分的年份; 「[TS]」这类性别标记也保留
            if _is_note(body, head):
                changed = True
                return ""
            if _full_name_like(body, in_library=match_key(body) in names.library):
                if not head:
                    changed = True
                    after = text[match.end() :].strip()
                    return body + (
                        "・" if after and after[0] not in _SEPARATORS else ""
                    )  # 整个名字写在括号里: 括号里就是名字
                if (
                    len(_fold(head)) > 2
                    and match_key(body) not in names.known
                    and match_key(body) != match_key(head)
                    and names.same_entity(head, body)
                ):
                    return match.group(
                        0
                    )  # 现名与旧名在库里是同一个实体: 「现名（旧名）」括号保留, 交给 split_actor_aliases 当别名
            changed = True
            dropped.append(body)
            return ""

        new = _BRACKET.sub(repl, text)
        if not changed:
            return text, dropped
        text = new


def _split_dot(name: str, names: _Names) -> list[str]:
    # 去掉中间的备注 (「竹内真琴・(7人目)・川原里奈」) 后留下的连续分隔符不算一段
    parts = [p.strip() for p in _split_outside_brackets(name) if p.strip()]
    bare = [_BRACKET_TAIL.sub("", p).strip() for p in parts]  # 「现名(旧名)」按现名判断
    if len(parts) > 1 and all(bare) and all(names.has(match_key(p)) or looks_like_person_name(p) for p in bare):
        return parts
    return [name]


def _split_outside_brackets(text: str) -> list[str]:
    """按分隔符切, 括号里的分隔符不切."""
    return split_outside_brackets(text, _SEPARATOR_RE)


def _strip_stray_brackets(text: str) -> str:
    """去掉没有配对的方括号 (``柏木こなつ]``); 配对的 (``れおな[TS]``) 不动."""
    while text.endswith("]") and text.count("]") > text.count("["):
        text = text[:-1].rstrip()
    while text.startswith("[") and text.count("[") > text.count("]"):
        text = text[1:].lstrip()
    return text


def _unwrap_wiki_link(text: str) -> str:
    """``[[本田瞳]`` ``[[南梨央奈]]`` 这类 wiki 链接残留的方括号: 整个名字被方括号包住的取里面; ``[TS]`` 之类标记不算."""
    text = text.replace("]]", "]").replace("[[", "[")
    match = _WIKI_LINK.fullmatch(text)
    return match[1] if match is not None and match[1] not in _KEEP_MARKS else text


def parse_cast_name(raw: str, known: Iterable[str] = ()) -> list[CastName]:
    """一个「出演者」格 / 一段名字文本 -> 清洗后的名字 (可能 0 个或多个), 带括号处理的明细; 已干净的原样 ``[CastName(raw.strip())]``.

    ``known``: 这一片 / 这一页名单里的别的名字 (原文); 与绑定的库里演员名单合起来, 是拆「・」连写与认括号里人名的依据 (见模块说明).
    """
    names = _Names(_ROSTER.get(), frozenset(match_key(n) for n in known))
    # wiki 链接残留的方括号 (``[[本田瞳]`` ``柏木こなつ]]``): 里面就是名字
    if _UNCONFIRMED.search(raw):
        return []
    noted = _ORDER_NOTE.sub("", _EDITOR_NOTE.sub("", raw)).strip()
    text, dropped = _resolve_brackets(_unwrap_wiki_link(noted), names)
    text = _COUNT.sub("", _ORDER_ROLE.sub("", HEADCOUNT_NOTE.sub("", text))).strip()
    text = _strip_stray_brackets(_APPEARS_TAIL.sub("", _TAIL.sub("", text).strip()).strip(" \t　/／、,・･"))
    out: list[CastName] = []
    for name in _split_dot(text, names):
        name = name.strip()
        if name and not _fold(name).isdigit():
            out.append(CastName(name, tuple(dropped)))
    return out


def clean_cast_names(raw: str, known: Iterable[str] = ()) -> list[str]:
    """``parse_cast_name`` 只要名字. 被丢掉的括号内容 (役名等) 与整个被丢掉的名字都记一条日志 (以后补规则用)."""
    parsed = parse_cast_name(raw, known)
    if not parsed:
        if _first_in_task(raw):
            logger.info("cast name dropped", raw=raw)
    elif parsed[0].dropped and _first_in_task(raw):
        logger.info(
            "cast name brackets dropped", raw=raw, names=[item.name for item in parsed], dropped=list(parsed[0].dropped)
        )
    return [item.name for item in parsed]


def stored_cast_names(values: Iterable[str]) -> list[str]:
    """(fork, Q310) 快照里早先版本的解析写下的名单 (演员资料页的 ``film_costars``, 演员快照不重新解析) 按现行口径再清洗一遍:
    角色标签拆开、备注去掉、「・」连写按名单拆; 已干净的原样."""
    listed = [HEADCOUNT_NOTE.sub("", value) for value in values]  # 先去人数说明: 否则带冒号的整段会被当成人数丢掉
    parts = [p for value in listed for p in split_outside_brackets(split_role_labels(value), _SLASH) if p.strip()]
    return list(dict.fromkeys(name for part in parts for name in clean_cast_names(part, known=parts)))


def has_cast_note(raw: str, known: Iterable[str] = ()) -> bool:
    """名字里带备注或连写 (``clean_cast_names`` 会改动它)."""
    return [item.name for item in parse_cast_name(raw, known)] != [raw.strip()]


def costar_display_name(raw: str) -> str:
    """共演候选 (DMM 系来源的「现名（旧名）」写法) 在待审里显示的名字: 括号前的现名; 同名区分的年份 (``佐々木玲奈(2013)``) 与没有括号的原样."""
    text = raw.strip()
    match = _TRAILING_BRACKET.match(text)
    if match is None or _YEAR.match(_fold(match["body"])):
        return text
    head = match["head"].strip()
    return head or text
