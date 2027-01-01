"""(fork) 译文记录的接替: 显示文字在翻译之后又清理过 (去套话、归一空白) 时, 记录不能就此断掉.

第二层的译文记录按字段取代: 某次处理没有新译文, 旧记录就标为作废. 简介沿用库里译文 (原文没变、只做清理) 时没有新译文事件,
于是现行简介对得上的记录都是作废的. 这里认出「现行文字就是这条译文 (清理过的)」, 由调用方保留它或写一条接替记录. 只补记录, 不改文字.
"""

from __future__ import annotations

import hashlib
import re
from collections.abc import Iterable, Mapping, Sequence
from difflib import SequenceMatcher
from typing import Literal

from ..llm.term_guard import fewer_term_guards, protect
from ..utils.text import normalize_long_text, strip_promo_boilerplate

__all__ = ["carried_by", "made_from_voided_text", "successor_row"]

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
    "fallback_from",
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


def made_from_voided_text(
    stored: str,
    text: str,
    voided: Iterable[str],
    outputs: Mapping[str, str],
    required: Sequence[str],
    aliases: Sequence[str],
) -> bool:
    """库里译文 ``stored`` 能证明是按一份已作废的打码还原文本译的, 而不是现在要译的 ``text``: 原文算是变了.

    ``voided`` 是还原记录历史里被取代的还原结果, ``outputs`` 是译文记录 (送翻译写法的哈希 -> 模型输出). 要有一条输出就是库里译文、
    输入是作废文本的记录, 且现在这份文本没有同样输出的记录. 证明不了 (没有记录, 或哈希因人名占位、清理而对不上) 一律返回假.
    """
    wanted = stored.strip()

    def translated(form: str) -> tuple[str, bool]:
        guarded = protect(form, required, aliases)
        sha = hashlib.sha256(guarded.text.strip().encode("utf-8")).hexdigest()
        output = outputs.get(sha)
        if output is None:  # (fork, A-04) 术语表加名字之前记的
            for older in fewer_term_guards(form, required, aliases):
                old_sha = hashlib.sha256(older.text.strip().encode("utf-8")).hexdigest()
                if (output := outputs.get(old_sha)) is not None:
                    sha, guarded = old_sha, older
                    break
        if output is None:
            return sha, False
        return sha, wanted in (output.strip(), (guarded.restore(output) or "").strip())

    def cleaned(value: str) -> str:
        return (strip_promo_boilerplate(value) or value).strip()

    now = cleaned(text)
    current = [translated(form) for form in (text, now)]
    if any(made for _, made in current):
        return False
    shas = {sha for sha, _ in current}
    for old in voided:
        if cleaned(old) == now:
            continue  # 只差宣传套话: 还原结果没变
        for form in (old, cleaned(old)):
            sha, made = translated(form)
            if made and sha not in shas:
                return True
    return False


def successor_row(row: dict[str, object], stored: str) -> dict[str, object]:
    """接替 ``row`` 的新记录: 来历照抄, 输出改成现行文字."""
    out: dict[str, object] = {k: row[k] for k in _ROW_KEYS if row.get(k) is not None}
    if carried_by(str(row.get("output") or ""), stored) != "same":
        out["output"] = stored
        out["output_sha256"] = hashlib.sha256(stored.encode("utf-8")).hexdigest()
    return out
