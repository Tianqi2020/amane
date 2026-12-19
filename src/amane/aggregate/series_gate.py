"""(fork) 系列取值的闸 (纯函数, 无 I/O).

系列名只认官方来源 (``actor_merge.OFFICIAL_ACTOR_SITES``: DMM 及其镜像、片商官网) 给的; 官方没给系列的, 别的来源给的可以补 (前提是它不是明显不是系列名的值; 这些来源各执一词时照旧按字段链顺序取第一个). 明显不是系列名的值一律不取, 按规则判, 不写死番号:

- 单个字符 (「B」): 站点把页面上的别的角标当成了系列;
- 与影片的类型标签相同 (「AV Debut」): 那是类别, 不是系列;
- 整句片名: 与任一来源的片名相同, 或包含了整个片名, 或占了片名绝大部分 (系列名常是片名的一部分, 但不会是整句片名).
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field

from ..utils.name_key import match_key
from .actor_merge import OFFICIAL_ACTOR_SITES

__all__ = ["SeriesGate", "build_series_gate", "not_a_series_reason"]

_MIN_CONTAINED = 8
"""系列名包含在片名里时, 至少要有这么多个字、且占片名 ``_MIN_SHARE`` 以上才当作「整句片名」(短系列名常是片名的一部分: 「○○シリーズ」)."""
_MIN_SHARE = 0.8


def not_a_series_reason(value: str, *, titles: Iterable[str], tags: Iterable[str]) -> str | None:
    """明显不是系列名的理由 (是系列名则为 ``None``)."""
    text = value.strip()
    key = match_key(text)
    if len(key) <= 1:
        return "单个字符"
    if key in {k for tag in tags if (k := match_key(tag))}:
        return "与影片的类型标签相同, 是类别不是系列"
    for title in titles:
        title_key = match_key(title)
        if not title_key:
            continue
        if key == title_key or title_key in key:
            return "是整句片名"
        if len(key) >= _MIN_CONTAINED and key in title_key and len(key) / len(title_key) >= _MIN_SHARE:
            return "是整句片名"
    return None


@dataclass
class SeriesGate:
    """一部片系列字段的取舍结果: ``allowed`` 是链上可取的来源键, ``rejected`` 是被闸挡下的来源键 -> 理由."""

    allowed: set[str] = field(default_factory=set)
    rejected: dict[str, str] = field(default_factory=dict)


def build_series_gate(
    candidates: Sequence[tuple[str, str]], *, titles: Iterable[str], tags: Iterable[str]
) -> SeriesGate:
    """``candidates``: 链上各来源 (来源键, 系列名), 按链顺序. 官方来源给的 (过形状关) 一律可取; 官方都没给时, 别的来源给的都可取 (各执一词时由字段链顺序定)."""
    gate = SeriesGate()
    title_list, tag_list = list(titles), list(tags)
    shaped: list[tuple[str, str]] = []
    for key, value in candidates:
        why = not_a_series_reason(value, titles=title_list, tags=tag_list)
        if why is not None:
            gate.rejected[key] = why
        else:
            shaped.append((key, value))
    official = [(k, v) for k, v in shaped if k.split(":", 1)[0] in OFFICIAL_ACTOR_SITES]
    if official:
        gate.allowed = {k for k, _ in official}
        gate.rejected.update({k: "官方来源有系列名, 只认官方的" for k, _ in shaped if k not in gate.allowed})
        return gate
    gate.allowed = {k for k, _ in shaped}  # 官方没给: 别的来源补, 它们各执一词时仍按字段链顺序取第一个 (照旧)
    return gate


def series_candidates(chain_keys: Sequence[str], values: Mapping[str, str | None]) -> list[tuple[str, str]]:
    """链上有系列值的来源 (保持链顺序)."""
    return [(key, value) for key in chain_keys if (value := values.get(key))]
