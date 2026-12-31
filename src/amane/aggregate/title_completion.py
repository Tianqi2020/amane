"""(fork) 站点截短的片名 (以省略号结尾) 换成本片别的来源给的完整写法.

只认「同一个标题的更长写法」: 去掉省略号后是另一个来源标题的开头 (比对键相同, 打码位按通配), 且多出来的部分里除了演员名、年龄、
括号里的站名 / 片商名之外还有正文. 百科站与 javbus 会在固定字数处截断而不带省略号, 所以互为开头的候选里取最长的那个;
比对键在中途就不同的不算同一个标题. 原标题本来就以省略号结尾的片子不受影响: 别的来源要么与它一样, 要么多出来的只是上面那些附注.
"""

import re
import unicodedata
from collections.abc import Collection, Sequence

from ..utils.name_key import match_key
from .unmask import wildcard_either

_ELLIPSIS_END = re.compile(r"(?:…|‥|\.{3}|・{3})+\s*$")
_BRACKETED = re.compile(r"【[^【】]*】|（[^（）]*）|\([^()]*\)|\[[^\[\]]*\]")
_AGE = re.compile(r"\d{1,2}\s*[歳才]|[（(]\s*\d{1,2}\s*[)）]")


def is_truncated(title: str) -> bool:
    return bool(_ELLIPSIS_END.search(title))


def _starts(longer: str, shorter: str) -> bool:
    """两个比对键: ``longer`` 以 ``shorter`` 开头 (打码位按通配) 且更长."""
    return len(longer) > len(shorter) and wildcard_either(shorter, longer[: len(shorter)])


def _adds_text(short_key: str, full_key: str, names: Collection[str]) -> bool:
    """``full_key`` 在 ``short_key`` 之后多出来的部分, 去掉演员名之后还有字母 / 汉字 / 假名."""
    extra = full_key[len(short_key) :]
    for name in sorted(names, key=len, reverse=True):
        extra = extra.replace(name, "")
    return any(ch.isalpha() for ch in extra)


def _body_key(title: str) -> str:
    """去掉括号附注 (站名、片商名、版次、读音) 与年龄后的比对键."""
    text = _AGE.sub("", title)
    while (stripped := _BRACKETED.sub("", text)) != text:
        text = stripped
    return match_key(text)


def complete_title(
    title: str,
    candidates: Sequence[tuple[str, str]],
    actor_names: Collection[str],
    *,
    cut: bool = False,
    whole: Collection[str] = (),
) -> tuple[str, str] | None:
    """``candidates`` 是按优先顺序排好的 (来源键, 标题); 返回补全用的那一条, 没有时 ``None``.

    ``actor_names`` 是本片各来源署过的名字 (含括号别名). ``cut``: 这个标题没带省略号, 但出自会按字数截断的站.
    ``whole``: 不按字数截断片名的来源键 (片商官网), 它的片名以省略号结尾是片名本身 (HUNTA-207 的官网全题)."""
    if not (cut or is_truncated(title)):
        return None
    base = _body_key(_ELLIPSIS_END.sub("", title))
    if not base:
        return None
    names = {key for name in actor_names if len(key := match_key(unicodedata.normalize("NFKC", name))) >= 2}
    best: tuple[str, str] | None = None
    best_key = base
    for key, other in candidates:
        if is_truncated(other) and key not in whole:
            continue
        other_key = _body_key(other)
        if _starts(other_key, base) and _adds_text(base, other_key, names):
            best, best_key = (key, other), other_key
            break
    if best is None:
        return None
    for key, other in candidates:
        other_key = _body_key(other)
        if (
            (key in whole or not is_truncated(other))
            and _starts(other_key, best_key)
            and _adds_text(best_key, other_key, names)
        ):
            best, best_key = (key, other), other_key
    return best
