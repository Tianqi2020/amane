"""(fork) 来源「出演者」栏 / 共演候选的名字清洗 (台账 Q213, 第二版): 去掉备注, 把连写的几个人拆开, 括号按种类处理.

sougouwiki 的作品行里, 名字旁常带编辑备注: 「(3人目)」「2人目」「宮野ゆかなほか計9名」「平清香(黄9番)ほか」「はるのるみ(青8番)」「(同僚)」,
也有用「・」把两个人连在一起写的 (「日高結愛・西尾れむ」). 照原样当名字会在共演待审里出现一堆不是人名的条目, 连写的真名也进不了名单.

规则 (统一在这里, ``parse_cast_name`` 带明细, ``clean_cast_names`` 只要名字):

- 括号 (全角 / 半角 / 方括号, 可嵌套, 由内向外):
  - 同名区分的年份 ``佐々木玲奈(2013)`` 保留;
  - 备注: 含数字 / 「番」/ 颜色字 / 「N人目」/ 役职词 (同僚 上司 妻 ...)、没有任何文字、或与括号前名字的姓相同 (``小西みか(小西)``) -> 连括号去掉;
  - 括号里是一个完整人名、能在库里的演员 / 别名表或这一片的名单里找到、又不是括号前那个人 -> 去掉括号, 记成 ``suspect_alias`` (疑似别名, 不自动当别名);
  - 其余 (sougouwiki 的括号多半是役名) -> 去掉括号, 记进 ``dropped`` 供日志.
  DMM 系来源的「现名（旧名）」不在这里清洗: 它们本来就是别名写法, 由 ``split_actor_aliases`` / ``costar_display_name`` 处理.
- 「N人目」、结尾的「ほか」「ほか計N名」「他N名」「他多数」去掉 (结尾单独一个「他」不删).
- 「・」「、」「／」连写: 拆开后**每一段**都对得上库里已有演员 / 这一片的名单, 或每一段都像完整的日本人名 (含汉字或平假名、至少 2 个字、没有字母数字、
  不是纯片假名) 才拆; 外国人名 (``ミア・カリファ``、``リリー・ハート``)、``A・Hさん``、``メロディー・雛・マークス`` 都不拆.
- 去完什么都不剩、或只剩数字的丢掉.
"""

from __future__ import annotations

import re
import unicodedata
from collections.abc import Collection, Generator, Iterable
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass

import structlog

from ..utils.name_key import match_key

__all__ = [
    "CastName",
    "cast_roster_scope",
    "clean_cast_names",
    "costar_display_name",
    "has_cast_note",
    "looks_like_person_name",
    "parse_cast_name",
]

_ROSTER: ContextVar[frozenset[str]] = ContextVar("amane_cast_roster", default=frozenset())
"""库里已有演员的比对键 (``name_key.match_key``); 由处理器在刮削前绑定."""


@contextmanager
def cast_roster_scope(keys: Iterable[str]) -> Generator[None]:
    """块内 (含其中创建的任务) 「・」连写按这份名单决定拆不拆; ``keys`` 是已有演员名 / 别名的比对键."""
    token = _ROSTER.set(frozenset(keys))
    try:
        yield
    finally:
        _ROSTER.reset(token)


_BRACKET = re.compile(r"[（(\[［【][^（()）\[\]［］【】]*[）)\]］】]")
_NOTE_BODY = re.compile(
    r"^(?:[0-9０-９一二三四五六七八九十]+人目.*|\S{0,2}[0-9０-９]+番|同僚|同期|友人|[0-9０-９]+)$",
)
_ASCII_MARK = re.compile(r"^[A-Za-z]{1,4}$")
_COUNT = re.compile(r"[0-9０-９一二三四五六七八九十]+人目")
_TAIL = re.compile(r"(?:ほか|他)(?:計?[0-9０-９]+名|多数)$|ほか$")
# 结尾单独一个「他」不删: 可能是名字的一部分; 只有「他N名」「他多数」「ほか」才是备注
_SEPARATORS = "・･、，,／/"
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
_PERSON_CHARS = re.compile(r"^[\u3040-\u309f\u30a0-\u30ff\u3400-\u4dbf\u4e00-\u9fffー々]+$")
_KANJI = re.compile(r"[\u3400-\u4dbf\u4e00-\u9fff]")
_HIRAGANA = re.compile(r"[\u3040-\u309f]")

logger = structlog.get_logger(__name__)


@dataclass(frozen=True)
class CastName:
    """清洗出的一个名字; ``suspect_alias`` 是括号里疑似别名的完整人名 (不自动当别名), ``dropped`` 是被去掉的括号内容 (役名等)."""

    name: str
    suspect_alias: str | None = None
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


def looks_like_person_name(part: str) -> bool:
    """像一个完整的日本人名: 只有汉字 / 假名, 至少 2 个字, 含汉字或平假名 (纯片假名多半是外国人名), 没有字母数字."""
    text = part.strip()
    return (
        len(text) >= 2
        and _PERSON_CHARS.match(text) is not None
        and (_KANJI.search(text) is not None or _HIRAGANA.search(text) is not None)
    )


def _resolve_brackets(text: str, roster: Collection[str]) -> tuple[str, str | None, list[str]]:
    """括号按规则处理 (见模块说明); 返回 (去掉括号后的文本, 疑似别名, 被丢掉的括号内容). 嵌套的由内向外."""
    suspect: str | None = None
    dropped: list[str] = []
    while True:
        changed = False

        def repl(match: re.Match[str], text: str = text) -> str:
            nonlocal changed, suspect
            body = match.group(0)[1:-1].strip()
            head = text[: match.start()].strip()
            if head and (_YEAR.match(_fold(body)) or _ASCII_MARK.match(body)):
                return match.group(0)  # 同名区分的年份; 「[TS]」这类字母标记 (性别标记) 也保留
            changed = True
            if _is_note(body, head):
                return ""
            if (
                head
                and looks_like_person_name(body)
                and match_key(body) in roster
                and match_key(body) != match_key(head)
            ):
                suspect = suspect or body
            else:
                dropped.append(body)
            return ""

        new = _BRACKET.sub(repl, text)
        if not changed:
            return text, suspect, dropped
        text = new


def _split_dot(name: str, roster: Collection[str]) -> list[str]:
    parts = [p.strip() for p in re.split(f"[{re.escape(_SEPARATORS)}]", name)]
    if len(parts) > 1 and all(parts) and all(match_key(p) in roster or looks_like_person_name(p) for p in parts):
        return parts
    return [name]


def parse_cast_name(raw: str, known: Iterable[str] = ()) -> list[CastName]:
    """一个「出演者」格 / 一段名字文本 -> 清洗后的名字 (可能 0 个或多个), 带括号处理的明细; 已干净的原样 ``[CastName(raw.strip())]``.

    ``known``: 这一片 / 这一页名单里的别的名字 (原文); 与绑定的库里演员名单合起来, 是拆「・」连写与认括号里人名的依据 (见模块说明).
    """
    roster = _ROSTER.get() | {match_key(n) for n in known}
    text, suspect, dropped = _resolve_brackets(raw.strip(), roster)
    text = _COUNT.sub("", text).strip()
    text = _TAIL.sub("", text).strip(" \t　/／、,・･")
    out: list[CastName] = []
    for name in _split_dot(text, roster):
        name = name.strip()
        if name and not _fold(name).isdigit():
            out.append(CastName(name, suspect, tuple(dropped)))
    return out


def clean_cast_names(raw: str, known: Iterable[str] = ()) -> list[str]:
    """``parse_cast_name`` 只要名字. 括号里的疑似别名 / 被丢掉的役名记一条日志 (以后补规则用)."""
    parsed = parse_cast_name(raw, known)
    for item in parsed[:1]:
        if item.suspect_alias or item.dropped:
            logger.info(
                "cast name brackets dropped",
                raw=raw,
                name=item.name,
                suspect_alias=item.suspect_alias,
                dropped=list(item.dropped),
            )
    return [item.name for item in parsed]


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
