"""(fork) 译文记录的接替: 显示文字在翻译之后又清理过 (去套话、归一空白) 时, 记录不能就此断掉.

第二层的译文记录按字段取代: 某次处理没有新译文, 旧记录就标为作废. 简介沿用库里译文 (原文没变、只做清理) 时没有新译文事件,
于是现行简介对得上的记录都是作废的. 这里认出「现行文字就是这条译文 (清理过的)」, 由调用方保留它或写一条接替记录. 只补记录, 不改文字.
"""

from __future__ import annotations

import re
from difflib import SequenceMatcher
from typing import Literal

from ..utils.text import normalize_long_text, strip_promo_boilerplate

__all__ = ["carried_by", "successor_row"]

_HOLDER = re.compile(r"(⟦T\d+⟧)")
_SAME_TEXT_RATIO = 0.9
_ROW_KEYS = (
    "task_id",
    "item_index",
    "target",
    "input_sha256",
    "source_key",
    "payload_sha256",
    "prompt_sha256",
    "model",
    "model_basis",
    "output",
    "output_sha256",
    "cache_hit",
    "translated_at",
    "retry_strategy",
)


def _squash(text: str) -> str:
    return re.sub(r"\s+", "", text)


def _fits(output: str, stored: str) -> bool:
    """带占位符的输出和落库文字是不是同一份."""
    parts = _HOLDER.split(_squash(output))
    if len(parts) == 1:
        return parts[0] == _squash(stored)
    pattern = "".join(".{1,40}?" if _HOLDER.fullmatch(p) else re.escape(p) for p in parts)
    return re.fullmatch(pattern, _squash(stored)) is not None


def carried_by(output: str, stored: str) -> Literal["same", "cleaned"] | None:
    """现行文字 ``stored`` 是不是记录里的译文 ``output``: 原样 (``same``)、清理 / 小改过 (``cleaned``)、不是 (``None``)."""
    if not output or not stored:
        return None
    cleaned = normalize_long_text(strip_promo_boilerplate(output)) or output
    if _fits(cleaned, stored) or _fits(output, stored):
        return "same"
    left, right = _squash(_HOLDER.sub("", cleaned)), _squash(stored)
    matcher = SequenceMatcher(None, left, right, autojunk=False)
    if matcher.real_quick_ratio() < _SAME_TEXT_RATIO or matcher.quick_ratio() < _SAME_TEXT_RATIO:
        return None
    return "cleaned" if matcher.ratio() >= _SAME_TEXT_RATIO else None


def successor_row(row: dict[str, object], stored: str) -> dict[str, object]:
    """接替 ``row`` 的新记录: 来历照抄, 输出改成现行文字."""
    out: dict[str, object] = {k: row[k] for k in _ROW_KEYS if row.get(k) is not None}
    if carried_by(str(row.get("output") or ""), stored) != "same":
        out["output"] = stored
        out.pop("output_sha256", None)
    return out
