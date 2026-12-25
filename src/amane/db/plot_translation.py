"""影片简介翻译状态 (fork, 台账 Q211): 按影片数据判断, 不靠任务记录.

「该译而没译成」(审计翻译组 2): 简介不是用户锁定的, 且是下面三种之一:

- 仍是日文: 平假名占「平假名 + 汉字」的比例不低于 ``UNTRANSLATED_HIRAGANA_RATIO`` (0.25). 中文译文里夹着的日文人名
  (汉字 + 少量假名) 比例远低于阈值, 不会误判. 片假名与长音 / 中点 (ー ・) 不计入: 外来语和人名里到处是它们, 中文译文里也常留着;
- 仍是英文原文: 没有汉字也没有假名的拉丁字母文字, 或拉丁字母远多于汉字与假名 (英文里夹着日文人名). 本来就是中文的不算;
- 是模型的拒答句 (``utils/refusal.py``).

译文失败时影片保留原文, 这三种就是没翻成的. 锁定的简介重译写不进去, 不列 (归在 ``OK``).

判定只有一份 Python 实现 (``plot_is_untranslated``); SQL 侧把它注册成 SQLite 标量函数 ``amane_plot_untranslated``
(所有 SQLite 连接建立时注册), 所以片库筛选与 ``POST /tasks/retranslate`` 找片口径一致. 另注册 ``amane_translation_refusal``,
供查「译文记录里写着拒答」的语句用.
"""

import re
from enum import StrEnum
from typing import Any

from sqlalchemy import ColumnElement, Integer, String, and_, cast, event, func, not_, or_
from sqlalchemy.engine import Engine
from sqlmodel import col

from ..enums import MetadataField
from ..utils.refusal import is_translation_refusal
from .models import Metadata

__all__ = [
    "UNTRANSLATED_HIRAGANA_RATIO",
    "PlotTranslationFilter",
    "plot_is_untranslated",
    "plot_translation_clause",
    "translation_refused",
]

UNTRANSLATED_HIRAGANA_RATIO = 0.25
_HIRAGANA = re.compile("[ぁ-ゖ]")  # U+3041..U+3096; 不含 ー (U+30FC) 与 ・ (U+30FB)
_KANA = re.compile("[ぁ-ゖァ-ヺｦ-ﾝ]")
_HAN = re.compile("[㐀-䶿一-鿿]")  # CJK 统一表意文字 (含扩展 A)
_LATIN = re.compile("[A-Za-zＡ-Ｚａ-ｚ]")
_LATIN_MIN = 40
_LATIN_DOMINANCE = 4
"""拉丁字母多于汉字与假名这么多倍 (且不少于 ``_LATIN_MIN`` 个) 才算英文原文夹着日文名字."""
_FUNC_NAME = "amane_plot_untranslated"
_REFUSAL_FUNC_NAME = "amane_translation_refusal"


class PlotTranslationFilter(StrEnum):
    UNTRANSLATED = "untranslated"
    """该译而没译成: 仍是日文或英文原文, 或是拒答句 (译文失败留原文, 或还没翻译)."""
    OK = "ok"
    """有简介, 且不算没译成 (已译成中文, 来源本来就是中文, 或用户锁定了)."""
    EMPTY = "empty"
    """没有简介."""


def plot_is_untranslated(plot: str | None) -> bool:
    """这段简介是「该译而没译成」(见模块说明; 是否锁定由调用方另看). 没有简介、纯数字符号都算否."""
    if not plot:
        return False
    # 整库筛选时每行调一次: 汉字只在用得着时才数 (绝大多数是中文译文)
    hiragana = len(_HIRAGANA.findall(plot))
    if hiragana and hiragana / (hiragana + len(_HAN.findall(plot))) >= UNTRANSLATED_HIRAGANA_RATIO:
        return True
    latin = len(_LATIN.findall(plot))
    if latin and not (_HAN.search(plot) or _KANA.search(plot)):
        return True
    if latin >= _LATIN_MIN and latin > _LATIN_DOMINANCE * (len(_HAN.findall(plot)) + len(_KANA.findall(plot))):
        return True
    return is_translation_refusal(plot)


@event.listens_for(Engine, "connect")
def _register_sql_function(dbapi_conn: Any, _record: Any) -> None:
    create = getattr(dbapi_conn, "create_function", None)  # 只有 SQLite 的连接有; 其他库 (r18dev 的 PostgreSQL) 跳过
    if create is not None:
        create(_FUNC_NAME, 1, lambda plot: int(plot_is_untranslated(plot)), deterministic=True)
        create(_REFUSAL_FUNC_NAME, 1, lambda text: int(is_translation_refusal(text)), deterministic=True)


def translation_refused(column: Any) -> ColumnElement[bool]:
    """``column`` 里存的是模型的拒答句."""
    return func.coalesce(func.amane_translation_refusal(column, type_=Integer), 0) == 1


def plot_translation_clause(kind: PlotTranslationFilter) -> ColumnElement[bool]:
    plot = col(Metadata.plot)
    has_plot = and_(plot.is_not(None), func.length(plot) > 0)
    unlocked = func.instr(cast(col(Metadata.locked_fields), String), f'"{MetadataField.PLOT}"') == 0
    # 先判正文再看锁定: ``locked_fields`` 排在 ``raw`` 大字段后面, 逐行读它要翻溢出页, 只给判成没翻的行读
    untranslated = and_(func.coalesce(func.amane_plot_untranslated(plot, type_=Integer), 0) == 1, unlocked)
    if kind is PlotTranslationFilter.UNTRANSLATED:
        return and_(has_plot, untranslated)
    if kind is PlotTranslationFilter.OK:
        return and_(has_plot, not_(untranslated))
    return or_(plot.is_(None), func.length(plot) == 0)
