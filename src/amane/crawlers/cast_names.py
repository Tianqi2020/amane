"""(fork) wiki 类来源「出演者」栏的名字清洗 (台账 Q213): 去掉备注, 把连写的几个人拆开.

sougouwiki 的作品行里, 名字旁常带编辑备注: 「(3人目)」「2人目」「宮野ゆかなほか計9名」「平清香(黄9番)ほか」「はるのるみ(青8番)」「(同僚)」,
也有用「・」把两个人连在一起写的 (「日高結愛・西尾れむ」). 照原样当名字会在共演待审里出现一堆不是人名的条目, 连写的真名也进不了名单.

规则 (只认下面这些备注, 括号里是别的内容的当别名保留, 交给 ``split_actor_aliases`` 处理):

- 括号备注: 「N人目…」(后面可跟「茶髪」之类的特征)「色+N番」(青8番)、「同僚」之类, 以及没有任何文字 (空括号、``[[]]``) 的括号, 连括号一起去掉; 括号可嵌套, 循环去到不再变.
- 「N人目」、结尾的「ほか」「ほか計N名」「他N名」「他多数」去掉 (结尾单独一个「他」不删).
- 「・」连写: 拆开后**每一段**都能对上已有演员 (库里的演员名与别名) 或这一片 / 这一页的名单里别的名字才拆; 对不上 (外国人名
  ``ミア・カリファ``、名字本身带中点、库里还没有的新人) 一律不拆. 名单由调用方传入 (``known``) 或经 ``cast_roster_scope`` 绑定
  (处理器在刮削前载入库里全部演员的比对键, 见 ``handlers/cast_roster.py``); 都没有时不拆.
- 去完什么都不剩、或只剩数字的丢掉.
"""

from __future__ import annotations

import re
import unicodedata
from collections.abc import Collection, Generator, Iterable
from contextlib import contextmanager
from contextvars import ContextVar

from ..utils.name_key import match_key

__all__ = ["cast_roster_scope", "clean_cast_names", "has_cast_note"]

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
_COUNT = re.compile(r"[0-9０-９一二三四五六七八九十]+人目")
_TAIL = re.compile(r"(?:ほか|他)(?:計?[0-9０-９]+名|多数)$|ほか$")
# 结尾单独一个「他」不删: 可能是名字的一部分; 只有「他N名」「他多数」「ほか」才是备注
_SEPARATORS = "・･"


def _is_note(body: str) -> bool:
    text = unicodedata.normalize("NFKC", body).strip()
    return not any(ch.isalnum() for ch in text) or bool(_NOTE_BODY.match(text))


def _drop_note_brackets(text: str) -> str:
    """备注括号 (见模块说明) 连括号一起去掉, 嵌套的由内向外去; 别的括号保留."""
    while True:
        changed = False

        def repl(match: re.Match[str]) -> str:
            nonlocal changed
            if _is_note(match.group(0)[1:-1]):
                changed = True
                return ""
            return match.group(0)

        text = _BRACKET.sub(repl, text)
        if not changed:
            return text


def _split_dot(name: str, roster: Collection[str]) -> list[str]:
    parts = [p.strip() for p in re.split(f"[{_SEPARATORS}]", name)]
    if len(parts) > 1 and all(parts) and all(match_key(p) in roster for p in parts):
        return parts
    return [name]


def clean_cast_names(raw: str, known: Iterable[str] = ()) -> list[str]:
    """一个「出演者」格 / 一段名字文本 -> 清洗后的名字 (可能 0 个或多个); 已是干净名字的原样返回 ``[raw.strip()]``.

    ``known``: 这一片 / 这一页名单里的别的名字 (原文); 与绑定的库里演员名单合起来, 是「・」连写能不能拆的依据 (见模块说明).
    """
    roster = _ROSTER.get() | {match_key(n) for n in known}
    text = _drop_note_brackets(raw.strip())
    text = _COUNT.sub("", text).strip()
    text = _TAIL.sub("", text).strip(" \t　/／、,・･")
    out: list[str] = []
    for name in _split_dot(text, roster):
        name = name.strip()
        if name and not unicodedata.normalize("NFKC", name).isdigit():
            out.append(name)
    return out


def has_cast_note(raw: str, known: Iterable[str] = ()) -> bool:
    """名字里带备注或连写 (``clean_cast_names`` 会改动它)."""
    return clean_cast_names(raw, known) != [raw.strip()]
