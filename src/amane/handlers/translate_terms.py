"""翻译前的术语表: 人名 (演员、别名、导演) 做占位符保护与译后校验, 片商 / 系列 / 厂牌名只进提示词参考表.

保护机制见 ``llm/term_guard.py``. 这里决定「哪些名字、按什么口径」.
"""

from __future__ import annotations

import re
from collections.abc import Iterable, Sequence

from ..llm.term_guard import compiled_term, is_katakana_name, squash
from ..utils.language import has_han

__all__ = ["actor_terms", "film_terms", "given_name_tokens", "known_names_in", "split_parenthetical", "usable_term"]

_MIN_GLOBAL_LEN = 3
_MAX_SHORT_KATAKANA = 3
_PAREN = re.compile(r"^(?P<base>[^()（）]+?)\s*[(（](?P<inner>[^()（）]+)[)）]$")


def usable_term(name: str, *, own: bool = False) -> bool:
    """名字能不能当术语: 本人 (展示名) 只要不是单字; 全库口径的名字 (其他演员、别名) 至少 3 字或恰为 2 个汉字,
    且 3 字以内的纯片假名名字不要 (「ニック」会嵌在テクニック里).

    过短的假名名字 (如「ひな」「りさ」) 会误伤普通词句里的同形片段, 故不作全库匹配.
    """
    name = name.strip()
    if len(name) < 2:
        return False
    if own:
        return True
    if len(name) <= _MAX_SHORT_KATAKANA and is_katakana_name(name):
        return False
    return len(name) >= _MIN_GLOBAL_LEN or all(has_han(ch) for ch in name)


def _in_text(name: str, text: str, squashed: str | None = None) -> bool:
    """名字按词边界出现在文本里. 先做去空格的子串预筛, 命中的才跑 (缓存过的) 带边界的正则."""
    if not name or squash(name) not in (squashed if squashed is not None else squash(text)):
        return False
    return compiled_term(name).search(text) is not None


def known_names_in(text: str, names: Iterable[str]) -> list[str]:
    """``names`` 中按词边界出现在 ``text`` 里、且够长可全库匹配的名字."""
    squashed = squash(text)
    return [n.strip() for n in names if usable_term(n) and _in_text(n.strip(), text, squashed)]


def split_parenthetical(name: str) -> tuple[str, str | None]:
    """``本名（别名）`` 拆成 ``(本名, 别名)``; 没有括号时别名为 ``None``."""
    match = _PAREN.match(name.strip())
    if match is None:
        return name.strip(), None
    return match["base"].strip(), match["inner"].strip()


def actor_terms(
    name: str,
    own_aliases: Iterable[str],
    text: str,
    known: tuple[Sequence[str], Sequence[str], Sequence[str]],
) -> tuple[list[str], list[str], list[str]]:
    """演员简介的术语表 ``(必需, 可省略, 片商系列参考表)``; ``known`` = ``Repository.list_protected_names()`` 的三组.

    必需 = 本人展示名, 加简介里出现的库内其他演员名; 可省略 = 本人别名、其他演员别名、2 个汉字的其他演员名
    (太短可能只是普通词; 译文可以省略, 保留则必须原样); 参考表 = 简介里出现的片商 / 系列 / 厂牌名
    (不做占位符, 只在提示词里要求不要音译成汉字).
    """
    people, orgs, known_aliases = known
    required = [name.strip()] if usable_term(name, own=True) and _in_text(name.strip(), text) else []
    optional: list[str] = []
    for n in known_names_in(text, people):
        (optional if len(n) <= 2 else required).append(n)
    optional += [n.strip() for n in own_aliases if usable_term(n) and _in_text(n.strip(), text)]
    optional += known_names_in(text, known_aliases)
    required = [*dict.fromkeys(required)]
    return (
        required,
        [*dict.fromkeys(n for n in optional if n not in required)],
        [*dict.fromkeys(known_names_in(text, orgs))],
    )


_KANA_RUN = re.compile(r"[ぁ-ゟァ-ヺー]{2,8}")
_NON_WORD = re.compile(r"[^぀-ヿ一-鿿々A-Za-z0-9]")


def given_name_tokens(names: Iterable[str], text: str) -> list[str]:
    """简介里单独写出的名 (不带姓的假名, 如『さり』): 文本里前后都不是字 (括号、标点、首尾) 的纯假名词, 且是本片演员某个写法 (展示名、别名)
    的结尾 (比整名短、至少 2 字). 这样的词是这位演员的名, 译文必须原样保留 (模型会把它意译成汉字); 不是名字的假名词不会是演员写法的结尾."""
    pool = [n.strip() for n in names if n and n.strip()]
    found: list[str] = []
    for m in _KANA_RUN.finditer(text):
        token = m.group(0)
        before = text[m.start() - 1] if m.start() > 0 else ""
        after = text[m.end()] if m.end() < len(text) else ""
        if (before and not _NON_WORD.match(before)) or (after and not _NON_WORD.match(after)):
            continue
        if token not in found and any(n != token and n.endswith(token) for n in pool):
            found.append(token)
    return found


def film_terms(
    actors: Iterable[str],
    directors: Iterable[str],
    aliases: Iterable[str],
    orgs: Iterable[str],
    text: str,
) -> tuple[list[str], list[str], list[str]]:
    """影片简介的术语表 ``(必需, 可省略, 参考表)``: 必需 = 该片演员与导演 (带括号的拆开, 括号里的写法算别名);
    可省略 = 这些演员在库里的别名 (全库口径, 过短的不要); 参考表 = 简介里出现的片商 / 发行商 / 系列名."""
    actors = list(actors)
    aliases = list(aliases)
    required: list[str] = []
    optional: list[str] = []
    # 本片演员的名 (不带姓) 单独出现在简介里时当必需名字: 展示名与别名都当来源, 别名只在这里按「本片演员的」口径用, 不进全库匹配.
    own_names = [split_parenthetical(a)[0] for a in actors] + aliases
    required += given_name_tokens(own_names, text)
    for raw in (*actors, *directors):
        base, inner = split_parenthetical(raw)
        if usable_term(base, own=True):
            required.append(base)
        if inner and usable_term(inner):
            optional.append(inner)
    optional += [a.strip() for a in aliases if usable_term(a)]
    required = [*dict.fromkeys(required)]
    glossary = [o.strip() for o in dict.fromkeys(orgs) if o and o.strip() and _in_text(o.strip(), text)]
    return required, [*dict.fromkeys(n for n in optional if n not in required)], glossary
