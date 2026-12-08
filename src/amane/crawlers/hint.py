"""``SearchHint`` 的比对: 站点结果是不是 hint 说的那一部片.

只用于同号有兄弟条目的刮削. 比对宁缺毋滥: 站点结果缺项 (没有年份 / 没有演员) 不算冲突.
"""

import re
import unicodedata
from collections.abc import Iterable

from .models import MediaMetadata, SearchHint

_YEAR_RE = re.compile(r"(?<!\d)(\d{4})(?!\d)")
# 汉字、平假名、片假名: 罗马音与拼音的演员名与这些名字无从比对.
_CJK_RE = re.compile(r"[぀-ヿ㐀-鿿豈-﫿]")


def _norm(value: str | None) -> str:
    text = unicodedata.normalize("NFKC", value or "").casefold()
    return "".join(ch for ch in text if unicodedata.category(ch)[0] not in "PZC")


def _name_keys(names: Iterable[str]) -> set[str]:
    """演员名的比对键: 去掉括号里的别名, 规范化后非空者; 不含汉字或假名的名字不参与."""
    keys: set[str] = set()
    for name in names:
        main = re.split(r"[(（]", name, maxsplit=1)[0]
        if _CJK_RE.search(main) and (key := _norm(main)):
            keys.add(key)
    return keys


def release_years(meta: MediaMetadata) -> set[int]:
    """站点结果里出现的发行年份 (发行日 / 实体版发售日 / 配信日)."""
    found = (_YEAR_RE.search(value or "") for value in (meta.release, meta.release_physical, meta.release_digital))
    return {int(m.group(1)) for m in found if m is not None}


def hint_conflict(meta: MediaMetadata, hint: SearchHint) -> str | None:
    """站点结果与 hint 明显不是同一部片时返回原因, 否则 None.

    年份: 站点给出了年份且没有一个等于 hint 年份. 演员: 双方都有汉字或假名的演员名, 且无一相同.
    """
    years = release_years(meta)
    if hint.year is not None and years and hint.year not in years:
        return f"year {sorted(years)} != {hint.year}"
    wanted = _name_keys(hint.actors)
    found = _name_keys(actor.name for actor in meta.actors)
    if wanted and found and not (wanted & found):
        return "actors disjoint"
    return None


def hint_matches(meta: MediaMetadata, hint: SearchHint) -> bool:
    """无冲突, 且至少有一项正向证据 (年份相符 / 片商或发行商相同 / 演员有交集)."""
    if hint_conflict(meta, hint) is not None:
        return False
    if hint.year is not None and hint.year in release_years(meta):
        return True
    for wanted, got in ((hint.studio, meta.studio), (hint.publisher, meta.publisher)):
        if _norm(wanted) and _norm(wanted) == _norm(got):
            return True
    return bool(_name_keys(hint.actors) & _name_keys(actor.name for actor in meta.actors))
