"""影片简介翻译状态 (fork, 台账 Q211): 按影片数据判断, 不靠任务记录.

「简介仍是日文」= 平假名占「平假名 + 汉字」的比例不低于 ``UNTRANSLATED_HIRAGANA_RATIO`` (0.25). 译文失败时影片保留原文, 这样的影片
就是没翻成的; 中文译文里夹着的日文人名 (汉字 + 少量假名) 比例远低于阈值, 不会误判. 片假名与长音 / 中点 (ー ・) 不计入:
外来语和人名里到处是它们, 中文译文里也常留着.

判定只有一份 Python 实现 (``plot_is_untranslated``); SQL 侧把它注册成 SQLite 标量函数 ``amane_plot_untranslated``
(所有 SQLite 连接建立时注册), 所以片库筛选与 ``POST /tasks/retranslate`` 找片口径一致. 另用 GLOB 先排除不含平假名的简介, 省得每行都调用.
"""

import re
from enum import StrEnum
from typing import Any

from sqlalchemy import Boolean, ColumnElement, Integer, and_, event, func, not_, or_
from sqlalchemy.engine import Engine
from sqlmodel import col

from .models import Metadata

__all__ = ["UNTRANSLATED_HIRAGANA_RATIO", "PlotTranslationFilter", "plot_is_untranslated", "plot_translation_clause"]

UNTRANSLATED_HIRAGANA_RATIO = 0.25
_HIRAGANA = re.compile("[ぁ-ゖ]")  # U+3041..U+3096; 不含 ー (U+30FC) 与 ・ (U+30FB)
_HAN = re.compile("[㐀-䶿一-鿿]")  # CJK 统一表意文字 (含扩展 A)
_FUNC_NAME = "amane_plot_untranslated"


class PlotTranslationFilter(StrEnum):
    UNTRANSLATED = "untranslated"
    """简介仍是日文 (译文失败留日文, 或还没翻译)."""
    OK = "ok"
    """有简介, 且不是日文 (已译成中文, 或来源本来就是中文 / 外文)."""
    EMPTY = "empty"
    """没有简介."""


def plot_is_untranslated(plot: str | None) -> bool:
    """平假名 ÷ (平假名 + 汉字) ≥ 0.25. 没有简介、没有平假名、没有汉字都算否."""
    if not plot:
        return False
    hiragana = len(_HIRAGANA.findall(plot))
    if hiragana == 0:
        return False
    return hiragana / (hiragana + len(_HAN.findall(plot))) >= UNTRANSLATED_HIRAGANA_RATIO


@event.listens_for(Engine, "connect")
def _register_sql_function(dbapi_conn: Any, _record: Any) -> None:
    create = getattr(dbapi_conn, "create_function", None)  # 只有 SQLite 的连接有; 其他库 (r18dev 的 PostgreSQL) 跳过
    if create is not None:
        create(_FUNC_NAME, 1, lambda plot: int(plot_is_untranslated(plot)), deterministic=True)


def plot_translation_clause(kind: PlotTranslationFilter) -> ColumnElement[bool]:
    plot = col(Metadata.plot)
    has_plot = and_(plot.is_not(None), func.length(plot) > 0)
    untranslated = and_(
        plot.op("GLOB", return_type=Boolean)("*[ぁ-ゖ]*"),
        func.coalesce(func.amane_plot_untranslated(plot, type_=Integer), 0) == 1,
    )
    if kind is PlotTranslationFilter.UNTRANSLATED:
        return and_(has_plot, untranslated)
    if kind is PlotTranslationFilter.OK:
        return and_(has_plot, not_(untranslated))
    return or_(plot.is_(None), func.length(plot) == 0)
