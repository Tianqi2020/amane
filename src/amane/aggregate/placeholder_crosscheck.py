"""生日占位写法的交叉检验 (纯函数, 无 I/O).

``birthday_precision.detect_placeholders`` 只看一个站自己的分布: 某个「月-日」扎堆就当占位. 但 07-07、03-03、01-01 这类好记的日子本来就有人真的生在
这天, 误判会把真生日降成年份. 交叉检验用别的来源对照: 对候选占位日期 D (站 S), 取在 S 上写着 D 的每位演员, 看别的**独立来源**
(不是 S 的抄录组、日期本身也不是它们的候选占位) 给的完整生日里:

- 年份一致、月日不同 = 冲突 (S 写的 D 是占位, 真生日在别处);
- 年份一致、月日也相同 = 一致 (D 是真生日);
- 年份不同: 不可比, 不计.

冲突比例 >= ``min_conflict_ratio`` (且可比的演员至少 ``min_pairs`` 位) 才判占位; 比例低 = 真生日, 去掉这条候选; 可比的演员不够 = 没法核对, 保留候选.
「日」类候选 (只知道年月) 同理, 比的是年月一致而日不同.
"""

from __future__ import annotations

from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass

from ..utils.dates import date_precision
from .birthday_precision import KIND_MONTH_DAY, PlaceholderEntry

__all__ = ["CrossCheckConfig", "CrossCheckStat", "cross_check_placeholders"]


@dataclass(frozen=True)
class CrossCheckConfig:
    min_pairs: int = 3
    min_conflict_ratio: float = 0.6


@dataclass(frozen=True)
class CrossCheckStat:
    entry: PlaceholderEntry
    agree: int
    conflict: int
    verdict: str
    """``placeholder`` 保留为占位 / ``genuine`` 真生日 (去掉) / ``unverified`` 可比的演员不够 (保留)."""

    @property
    def pairs(self) -> int:
        return self.agree + self.conflict

    @property
    def ratio(self) -> float:
        return self.conflict / self.pairs if self.pairs else 0.0

    @property
    def label(self) -> str:
        return f"{self.entry.site}:{self.entry.value}"


def _matches(entry: PlaceholderEntry, value: str) -> bool:
    return value[5:10] == entry.value if entry.kind == KIND_MONTH_DAY else value[8:10] == entry.value


def _key(entry: PlaceholderEntry, value: str) -> str:
    """可比的前缀: 月日类比年份, 日类比年月."""
    return value[:4] if entry.kind == KIND_MONTH_DAY else value[:7]


def cross_check_placeholders(
    entries: Iterable[PlaceholderEntry],
    per_actor: Mapping[int, Mapping[str, str]],
    config: CrossCheckConfig | None = None,
    *,
    group_of: Callable[[str], str] = lambda site: site,
) -> tuple[list[PlaceholderEntry], list[CrossCheckStat]]:
    """``per_actor``: 演员 id -> 站 -> 该站快照的生日. 返回 ``(保留的候选, 每条候选的核对统计)``."""
    cfg = config or CrossCheckConfig()
    candidates = list(entries)
    flagged: dict[str, list[PlaceholderEntry]] = {}
    for entry in candidates:
        flagged.setdefault(entry.site, []).append(entry)

    def is_flagged(site: str, value: str) -> bool:
        return any(_matches(e, value) for e in flagged.get(site, ()))

    kept: list[PlaceholderEntry] = []
    stats: list[CrossCheckStat] = []
    for entry in candidates:
        agree = conflict = 0
        for sites in per_actor.values():
            mine = sites.get(entry.site)
            if mine is None or date_precision(mine) != "day" or not _matches(entry, mine):
                continue
            verdicts: set[bool] = set()
            for site, other in sites.items():
                if site == entry.site or group_of(site) == group_of(entry.site):
                    continue
                if date_precision(other) != "day" or is_flagged(site, other):
                    continue
                if _key(entry, other) != _key(entry, mine):
                    continue  # 年份(年月)不同: 不可比
                verdicts.add(other[5:] == mine[5:] if entry.kind == KIND_MONTH_DAY else other[8:] == mine[8:])
            if verdicts:  # 一位演员只计一票: 有任何独立来源与它一致就算一致
                if True in verdicts:
                    agree += 1
                else:
                    conflict += 1
        pairs = agree + conflict
        if pairs < cfg.min_pairs:
            verdict = "unverified"
        elif conflict / pairs >= cfg.min_conflict_ratio:
            verdict = "placeholder"
        else:
            verdict = "genuine"
        stats.append(CrossCheckStat(entry, agree, conflict, verdict))
        if verdict != "genuine":
            kept.append(entry)
    return kept, stats
