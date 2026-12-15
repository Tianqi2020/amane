"""影片简介翻译状态 (fork, 台账 Q211): 按影片数据判断, 不靠任务记录.

「简介仍是日文」= 简介里的假名 (平假名与片假名, U+3040 到 U+30FF) 不少于 ``min_kana`` 个; 译文失败时影片保留原文, 所以这样的影片就是
没翻成的 (阈值排除正文里夹的零星日文名词). 口径与 ``POST /tasks/retranslate`` 找片的 ``list_untranslated_plot_files`` 一致:
SQLite 没有内置正则, 这里用 GLOB 的字符范围: ``*[假名]*[假名]*...`` 重复 ``min_kana`` 次, 能匹配就说明至少有这么多个假名.
"""

from enum import StrEnum

from sqlalchemy import Boolean, ColumnElement, and_, func, not_, or_
from sqlmodel import col

from .models import Metadata

__all__ = ["PlotTranslationFilter", "kana_glob", "plot_translation_clause"]

_KANA_CLASS = "[぀-ヿ]"


class PlotTranslationFilter(StrEnum):
    UNTRANSLATED = "untranslated"
    """简介仍含大量假名 (译文失败留日文, 或还没翻译)."""
    OK = "ok"
    """有简介, 且不含大量假名 (已译成中文, 或来源本来就是中文 / 外文)."""
    EMPTY = "empty"
    """没有简介."""


def kana_glob(min_kana: int) -> str:
    """匹配「至少 ``min_kana`` 个假名」的 GLOB 模式."""
    return "*" + (_KANA_CLASS + "*") * min_kana


def plot_translation_clause(kind: PlotTranslationFilter, min_kana: int) -> ColumnElement[bool]:
    plot = col(Metadata.plot)
    has_plot = and_(plot.is_not(None), func.length(plot) > 0)
    many_kana = plot.op("GLOB", return_type=Boolean)(kana_glob(min_kana))
    if kind is PlotTranslationFilter.UNTRANSLATED:
        return and_(has_plot, many_kana)
    if kind is PlotTranslationFilter.OK:
        return and_(has_plot, not_(many_kana))
    return or_(plot.is_(None), func.length(plot) == 0)
