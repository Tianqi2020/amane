"""系列名本身有没有问题: 被当成系列的片名 / 品番, 或短得不像系列名. 只判断, 不改; 结果进分类查重的待审 (``handlers/facet_dedup.py``).

不按具体番号写死, 只看形状:

- 品番: 系列名长得像番号 (``SSIS-001``) 或就是它自己某部片的番号.
- 片名: 系列在库里只有 1 部, 且系列名与那部片去掉演员名和末尾数字后的片名几乎一样 (来源站把片名填进了系列栏;
  多部片共用的系列名即使与片名相同 (如「某某痴漢」第 1 集) 是真系列, 不提).
- 过短: 去掉空白标点后只剩 1 个字, 或全是半角字母数字且不足 3 个字符 (``B``).
"""

import re
from collections.abc import Sequence
from dataclasses import dataclass
from difflib import SequenceMatcher

from .name_key import match_key
from .name_variant_key import variant_key

_CODE = re.compile(r"^[A-Za-z]{2,8}[-_ ]?\d{2,6}$")
_TITLE_RATIO = 0.9
"""系列名与片名 (去演员名与末尾数字后) 的相似度达到这个值才算「就是片名」."""
_TRAILING = re.compile(r"[\s\d０-９]+$")


@dataclass(frozen=True)
class SeriesFilm:
    number: str
    title: str
    actors: Sequence[str]


def _strip_title(title: str, actors: Sequence[str]) -> str:
    text = title
    for actor in sorted(actors, key=len, reverse=True):
        if actor:
            text = text.replace(actor, " ")
    return _TRAILING.sub("", text.strip())


def series_name_problem(series: str, films: Sequence[SeriesFilm], *, is_known_series: bool = False) -> str | None:
    """系列名有问题时返回中文说明, 没问题返回 None. ``films`` 是库里挂在这个系列下的全部影片.

    ``is_known_series``: DMM 快照核对过它是真系列 (有系列编号), 不按「片名当系列」提."""
    key = match_key(series)
    compact = re.sub(r"\s+", "", series)
    if len(key) <= 1 or (compact.isascii() and compact.isalnum() and len(compact) < 3):
        return f"系列名过短 (「{series}」只有 {max(len(key), 1)} 个字), 多半是来源站的垃圾值"
    code_key = re.sub(r"[-_ ]", "", series).lower()
    numbers = {re.sub(r"[-_ ]", "", film.number).lower() for film in films}
    if _CODE.match(series.strip()) or code_key in numbers:
        return f"系列名是番号 / 品番 (「{series}」), 不是系列"
    if len(films) == 1 and not is_known_series:
        stripped = _strip_title(films[0].title, films[0].actors)
        first, second = variant_key(series), variant_key(stripped)
        if first and second and SequenceMatcher(None, first, second, autojunk=False).ratio() >= _TITLE_RATIO:
            return f"系列只有 1 部 ({films[0].number}), 且系列名与它的片名几乎一样, 像是把片名当成了系列"
    return None


__all__ = ["SeriesFilm", "series_name_problem"]
