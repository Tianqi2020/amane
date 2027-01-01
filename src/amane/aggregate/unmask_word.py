"""(fork) 全库同一处打码只定一次 (用户 2026-12-21 选定): 词表定不下、几个整词都能填的打码, 按「候选整词」归成一个键, 全库一个判定.

- 键 (``word_key``): 候选整词排序后相连, 不看是哪部片、哪段文字、打码字是 ● 还是 ○.
- 判定的先后: 单部的人工判定 (``unmask_decisions``, 在 ``unmask.unmask_text`` 里先套) > 全库的人工判定 (``unmask_word_decisions``,
  ``apply_word_decisions``) > 大模型逐部裁决 (``unmask_llm``, 看每部的上下文). 审核页可以只改一处、只改勾选的几部 (都写单部判定)
  或改全库 (写全库判定, 以后新进的片也照它), 见 ``api/routes/unmask_records.py``.
- 全库判定只由人定: 大模型不看上下文按键作答会填错 (同一组候选在不同片里该填的字不同, 12-21 副本实测), 所以大模型照旧逐部问.

纯函数, 不联网、不碰库.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass

from ..enums import UnmaskDecisionAction
from .unmask import (
    REFERENCE_METHODS,
    SERIES_NAME_REASONS,
    FieldUnmask,
    UnmaskMethod,
    UnmaskSpan,
    UnmaskStatus,
)

__all__ = [
    "WordDecision",
    "WordDecisions",
    "apply_word_decisions",
    "keep_filled",
    "key_words",
    "word_key",
]

KEY_SEPARATOR = "/"


def word_key(span: UnmaskSpan) -> str | None:
    """全库「同一处打码」的键; 候选整词与候选写法对不齐 (少于两个、有重复、个数不同) 时为 None (这一处按单部处理)."""
    words = span.words
    if len(words) < 2 or len(set(words)) != len(words) or len(words) != len(span.options):
        return None
    if any(not word or KEY_SEPARATOR in word for word in words):
        return None
    return KEY_SEPARATOR.join(sorted(words))


def key_words(key: str) -> list[str]:
    """键里的候选整词 (已排序)."""
    return key.split(KEY_SEPARATOR)


def fill_for(span: UnmaskSpan, word: str) -> str | None:
    """选定的整词在这一处要填的字; 这一处的候选里没有这个词时为 None."""
    if word not in span.words:
        return None
    return span.options[span.words.index(word)]


@dataclass(frozen=True)
class WordDecision:
    """一个键的全库人工判定: 填某个候选整词, 或保留打码."""

    action: UnmaskDecisionAction
    word: str | None = None


WordDecisions = Mapping[str, WordDecision]
"""键 → 全库人工判定 (只含当前有效的)."""

MANUAL_WORD_REASON = "人工审定 (全库同一打码)"
MANUAL_WORD_KEEP_REASON = "人工定为保留打码 (全库同一打码)"


def _decide(record: FieldUnmask, choose: Mapping[int, UnmaskSpan]) -> FieldUnmask:
    """把 ``choose`` (这条记录里第几处 → 新判定) 套进记录, 还原后的值同步改. 没有要改的原样返回同一对象."""
    if not choose:
        return record
    restored = record.restored
    spans: list[UnmaskSpan] = []
    for i, span in enumerate(record.spans):
        new = choose.get(i)
        if new is None:
            spans.append(span)
            continue
        if new.fill is not None and new.status in (
            UnmaskStatus.APPLIED,
            UnmaskStatus.REVIEW,
        ):  # 待审但值里留着旧字的也写
            restored = restored[: new.start] + new.fill + restored[new.end :]
        spans.append(new)
    return record.model_copy(update={"restored": restored, "spans": spans})


def apply_word_decisions(records: Sequence[FieldUnmask], decisions: WordDecisions) -> list[FieldUnmask]:
    """全库人工判定套到待审的处 (单部人工判定已套过的不再是待审, 不受影响). 返回新记录, 不改入参."""
    if not decisions:
        return list(records)
    out: list[FieldUnmask] = []
    for record in records:
        choose: dict[int, UnmaskSpan] = {}
        for i, span in enumerate(record.spans):
            key = word_key(span) if span.status is UnmaskStatus.REVIEW else None
            decision = decisions.get(key) if key is not None else None
            if decision is None:
                continue
            if decision.action is UnmaskDecisionAction.KEEP_MASKED:
                choose[i] = span.model_copy(
                    update={
                        "status": UnmaskStatus.KEPT,
                        "fill": None,
                        "method": UnmaskMethod.MANUAL,
                        "by_word": True,
                        "reason": MANUAL_WORD_KEEP_REASON,
                    }
                )
                continue
            fill = fill_for(span, decision.word) if decision.word is not None else None
            if decision.action is not UnmaskDecisionAction.FILL or fill is None:
                continue
            choose[i] = span.model_copy(
                update={
                    "status": UnmaskStatus.APPLIED,
                    "fill": fill,
                    "method": UnmaskMethod.MANUAL,
                    "suggestion": None,
                    "by_word": True,
                    "reason": MANUAL_WORD_REASON,
                }
            )
        out.append(_decide(record, choose))
    return out


def _keep_scores(records: Sequence[FieldUnmask], prior: Sequence[FieldUnmask]) -> list[FieldUnmask]:
    scored = {
        (record.field, record.original, span.start, span.masked, tuple(span.options)): span
        for record in prior
        for span in record.spans
        if span.scores or span.model_unanswered  # 主模型没作答的处可能没有分数, 标记也要带
    }
    out: list[FieldUnmask] = []
    for record in records:
        choose: dict[int, UnmaskSpan] = {}
        for i, span in enumerate(record.spans):
            old = scored.get((record.field, record.original, span.start, span.masked, tuple(span.options)))
            if (
                old is not None
                and not span.scores
                and not span.model_unanswered
                and span.status is UnmaskStatus.REVIEW
                and not _outdated_keep(old, span)
            ):
                update: dict[str, object] = {
                    "scores": dict(old.scores),
                    "model_reason": old.model_reason,
                    "model": old.model,
                }
                if old.model_unanswered:
                    update["model_unanswered"] = True
                choose[i] = span.model_copy(update=update)
        out.append(_decide(record, choose))
    return out


def _model_kept(span: UnmaskSpan) -> bool:
    """(Q568) 大模型判为不是审查打码、原样保留的处 (``unmask_llm.is_model_kept``)."""
    return span.status is UnmaskStatus.KEPT and span.method is UnmaskMethod.LLM


def _outdated_keep(old: UnmaskSpan, span: UnmaskSpan) -> bool:
    """模型当时没看到来源写法就判了保留, 这次来源给了写法: 以来源为准, 旧的保留答复作废."""
    return _model_kept(old) and bool(span.sources)


def keep_filled(
    records: Sequence[FieldUnmask], prior: Sequence[FieldUnmask], decisions: WordDecisions
) -> list[FieldUnmask]:
    """(fork) 库里已经自动填好的处, 规则改了也不退回打码或待审: 沿用 ``prior`` (这部当前有效的记录) 里的判定.
    例外: 模型填的处重新问模型、两个以上候选达到门槛时退回待审 (``unmask_llm.apply_rulings``).
    以前由词表 / 上下文 / 规则 / 同片证据直接填的 (``REFERENCE_METHODS``) 同样沿用旧字, 但算「待模型复核」(用户 12-30, Q406): 出题时重新问, 模型答了按模型, 没答 / 请求失败 / 没配模型就保留旧字.
    (Q568) 模型判为不是审查打码、原样保留的处, 这次规则判成待审时也沿用 (只换待审的处); 有模型时同样按现在的选项再判、沿用上次的答案.
    后来来源给了写法的 (``sources``, 模型当时没看到) 不沿用, 以来源为准.

    只看同一字段、同一份原文、同一处. 这次判出了字的 (依据更好、换了写法) 按这次的; 这次由人定的按人的;
    原来是人工填的不沿用 (人撤回了判定就该回到自动判定); 旧处的键已有全库人工判定 (``decisions``) 的也不沿用, 不能盖过人定的.
    打码字之间夹着空白的不沿用 (整段替换会吃掉空白). 仍待审、候选没变的处带上存下的模型分数 (离线重审不丢). 返回新记录, 不改入参.
    """
    records = _keep_scores(records, prior)
    filled = {
        (record.field, record.original, span.start, span.masked): span
        for record in prior
        for span in record.spans
        if (
            (
                (
                    span.status is UnmaskStatus.APPLIED
                    or (
                        span.status is UnmaskStatus.REVIEW and span.method in REFERENCE_METHODS
                    )  # 复核后待审、值里仍是旧字
                )
                and span.fill is not None
                and span.method is not UnmaskMethod.MANUAL
                # 系列名取官方写法的处字数与打码不同 (Q524), 它是值里唯一一处打码, 换进去不影响别处下标
                and (
                    span.end - span.start == len(span.fill)
                    or (span.reason in SERIES_NAME_REASONS and len(record.spans) == 1)
                )
            )
            or _model_kept(span)  # (Q568) 模型判为保留原样的处: 规则又判成待审时照旧保留 (没配模型也保住)
        )
        and word_key(span) not in decisions
    }
    if not filled:
        return list(records)
    out: list[FieldUnmask] = []
    for record in records:
        choose: dict[int, UnmaskSpan] = {}
        for i, span in enumerate(record.spans):
            if span.status is UnmaskStatus.APPLIED or span.method is UnmaskMethod.MANUAL:
                continue
            old = filled.get((record.field, record.original, span.start, span.masked))
            if (
                old is not None
                and old.end == span.end
                and (span.status is UnmaskStatus.REVIEW or not _model_kept(old))
                and not _outdated_keep(old, span)
            ):
                choose[i] = old
        out.append(_decide(record, choose))
    return out
