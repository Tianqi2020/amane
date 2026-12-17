"""``SearchHint`` 的比对: 站点结果是不是 hint 说的那一部片.

只用于同号有兄弟条目的刮削. 比对宁缺毋滥: 站点结果缺项 (没有年份 / 没有演员) 不算冲突.
"""

import re
import unicodedata
from collections.abc import Iterable

from ..utils.name_key import match_key
from .models import MediaMetadata, SearchHint

_YEAR_RE = re.compile(r"(?<!\d)(\d{4})(?!\d)")
# 汉字、平假名、片假名: 罗马音与拼音的演员名与这些名字无从比对.
_CJK_RE = re.compile(r"[぀-ヿ㐀-鿿豈-﫿]")


def _norm(value: str | None) -> str:
    text = unicodedata.normalize("NFKC", value or "").casefold()
    return "".join(ch for ch in text if unicodedata.category(ch)[0] not in "PZC")


def _name_keys(names: Iterable[str]) -> set[str]:
    """演员名的比对键: 去掉括号里的别名, 繁简与新旧字形归一后非空者; 不含汉字或假名的名字 (罗马音) 不参与."""
    keys: set[str] = set()
    for name in names:
        main = re.split(r"[(（]", name, maxsplit=1)[0]
        if _CJK_RE.search(main) and (key := match_key(main)):
            keys.add(key)
    return keys


def release_years(meta: MediaMetadata) -> set[int]:
    """站点结果里出现的发行年份 (发行日 / 实体版发售日 / 配信日)."""
    found = (_YEAR_RE.search(value or "") for value in (meta.release, meta.release_physical, meta.release_digital))
    return {int(m.group(1)) for m in found if m is not None}


YEAR_TOLERANCE = 1
"""年份允许的偏差: 配信与实体版、旧 NFO 与站点常差一年 (跨年发售), 差一年时还要片商或演员佐证才算同一部."""


def _maker_matches(meta: MediaMetadata, hint: SearchHint) -> bool:
    wanted = {n for n in (_norm(hint.studio), _norm(hint.publisher)) if n}
    got = {n for n in (_norm(meta.studio), _norm(meta.publisher)) if n}
    return bool(wanted & got)


def _actors_match(meta: MediaMetadata, hint: SearchHint) -> bool:
    return bool(_name_keys(hint.actors) & _name_keys(actor.name for actor in meta.actors))


def _year_gap(meta: MediaMetadata, hint: SearchHint) -> int | None:
    """站点年份与 hint 年份最小的差; 任一侧没有年份为 None."""
    years = release_years(meta)
    if hint.year is None or not years:
        return None
    return min(abs(year - hint.year) for year in years)


def can_distinguish(hint: SearchHint) -> bool:
    """hint 能区分同号的两部片: 有年份, 或有汉字 / 假名的演员名 (只有片商或罗马音演员不够)."""
    return hint.year is not None or bool(_name_keys(hint.actors))


def year_gap(meta: MediaMetadata, hint: SearchHint) -> int | None:
    """站点年份与 hint 年份最小的差; 任一侧没有年份为 None."""
    return _year_gap(meta, hint)


def actors_match(meta: MediaMetadata, hint: SearchHint) -> bool:
    """双方都有汉字或假名的演员名, 且至少一个相同 (繁简字形不计差异); 只有罗马音时不算."""
    return _actors_match(meta, hint)


def hint_conflict(meta: MediaMetadata, hint: SearchHint) -> str | None:
    """站点结果与 hint 明显不是同一部片时返回原因, 否则 None.

    年份: 站点给出了年份, 与 hint 年份相差超过 ``YEAR_TOLERANCE``; 差在 ``YEAR_TOLERANCE`` 以内但不相等时,
    片商 / 发行商与演员都对不上也算冲突. 演员: 双方都有汉字或假名的演员名, 且无一相同.
    """
    gap = _year_gap(meta, hint)
    if gap is not None and gap > YEAR_TOLERANCE:
        return f"year {sorted(release_years(meta))} != {hint.year}"
    if gap is not None and gap > 0 and not (_maker_matches(meta, hint) or _actors_match(meta, hint)):
        return f"year {sorted(release_years(meta))} != {hint.year} without maker or actor match"
    wanted = _name_keys(hint.actors)
    found = _name_keys(actor.name for actor in meta.actors)
    if wanted and found and not (wanted & found):
        return "actors disjoint"
    return None


def year_conflict_corroborated(meta: MediaMetadata, hint: SearchHint) -> bool:
    """与 hint 的冲突只在发行年份上, 且片商 / 发行商或演员至少一项相符 (库里已核实的商品据此才能压过年份线索).

    演员完全不交叉、片商与演员都对不上、没有年份差别 (冲突不是年份引起的) 都不算; 没有冲突当然也算."""
    if hint_conflict(meta, hint) is None:
        return True
    wanted = _name_keys(hint.actors)
    found = _name_keys(actor.name for actor in meta.actors)
    if wanted and found and not (wanted & found):
        return False
    gap = _year_gap(meta, hint)
    return gap is not None and gap > 0 and (_maker_matches(meta, hint) or _actors_match(meta, hint))


def hint_matches(meta: MediaMetadata, hint: SearchHint) -> bool:
    """无冲突, 且至少有一项正向证据 (年份相符 / 片商或发行商相同 / 演员有交集)."""
    if hint_conflict(meta, hint) is not None:
        return False
    if _year_gap(meta, hint) == 0:
        return True
    return _maker_matches(meta, hint) or _actors_match(meta, hint)
