"""测试辅助: 清单 A-32 (用户 12-30, Q406) 之后, 词表 / 上下文 / 规则 / 同片证据选出的字不再直接填, 而是作参考交大模型判.
测规则「选了哪个字」的用例用这里的 ``unmask_text`` / ``unmask_metadata``: 把待审里带「作参考」理由的建议字当成选定的字填上
(状态 ``applied``, 方法与词不变). 要测「不直接填」本身的用例直接用 ``amane.aggregate.unmask`` 里的函数."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import Any

from amane.aggregate import unmask as _unmask
from amane.aggregate.unmask import FieldUnmask, UnmaskSpan, UnmaskStatus, set_field_value
from amane.aggregate.unmask_guards import asks_reference


def _picked(span: UnmaskSpan) -> bool:
    return span.status is UnmaskStatus.REVIEW and asks_reference(span.reason) and bool(span.suggestion)


def _promote(restored: str, spans: Sequence[UnmaskSpan]) -> tuple[str, list[UnmaskSpan]]:
    chars = list(restored)
    out: list[UnmaskSpan] = []
    for span in spans:
        if _picked(span):
            assert span.suggestion is not None
            chars[span.start : span.end] = list(span.suggestion)
            span = span.model_copy(update={"status": UnmaskStatus.APPLIED, "fill": span.suggestion, "suggestion": None})
        out.append(span)
    return "".join(chars), out


def unmask_text(value: str, others: Mapping[str, str], *args: Any, **kwargs: Any) -> tuple[str, list[UnmaskSpan]]:
    restored, spans = _unmask.unmask_text(value, others, *args, **kwargs)
    return _promote(restored, spans)


def unmask_metadata(meta: Any, raw: Mapping[str, Mapping[str, object]], *args: Any, **kwargs: Any) -> list[FieldUnmask]:
    results = _unmask.unmask_metadata(meta, raw, *args, **kwargs)
    out: list[FieldUnmask] = []
    for item in results:
        restored, spans = _promote(item.restored, item.spans)
        set_field_value(meta, item.field, restored)
        out.append(item.model_copy(update={"restored": restored, "spans": spans}))
    return out
