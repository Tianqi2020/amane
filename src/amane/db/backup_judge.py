"""(fork) 同一个库的几份备份之间比行数: 哪些完整、哪些内容变少、哪些缺表, 以及要钉住哪一份. 纯计算.

参照是时间在前、没缺表的最近一份. 有数据的表变空或少一半以上, 或 ``KEY_TABLES`` 少 5% 以上, 这份算内容变少
(``KEY_TABLES`` 另外和此前好备份里行数最多的那份比, 防止每次少一点); 变少之前的最后一份好备份钉住, 直到用户确认.
库结构版本不同时, 不见了的表不算缺失.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime
from enum import StrEnum

KEY_TABLES = ("metadata", "media_files", "actors", "snapshots")
"""影片、媒体文件、演员、来源快照: 少 5% 以上就算变少."""


class Verdict(StrEnum):
    GOOD = "good"
    REDUCED = "reduced"
    BAD = "bad"
    """当时版本该有的表缺了."""


@dataclass(frozen=True)
class Candidate:
    """一份打得开、完整性检查通过的备份."""

    name: str
    when: datetime
    rows: Mapping[str, int]
    version: str = ""
    registered: bool = False
    """做完时登记过行数 (和原库核对过)."""


@dataclass(frozen=True)
class Pin:
    """变少之前的最后一份好备份."""

    at: datetime
    """发现变少的那份备份的时间."""
    tables: dict[str, tuple[int, int]]


@dataclass
class Judgement:
    verdicts: dict[str, Verdict] = field(default_factory=dict)
    pins: dict[str, Pin] = field(default_factory=dict)
    reduced: dict[str, dict[str, tuple[int, int]]] = field(default_factory=dict)
    missing: dict[str, list[str]] = field(default_factory=dict)


def _lost_key(before: int, after: int) -> bool:
    return before > 0 and (before - after) * 20 >= before


def _shrunk(before: Mapping[str, int], after: Mapping[str, int]) -> dict[str, tuple[int, int]]:
    result: dict[str, tuple[int, int]] = {}
    for table, count in before.items():
        if count <= 0 or table not in after:
            continue
        now = after[table]
        if now == 0 or now * 2 < count or (table in KEY_TABLES and _lost_key(count, now)):
            result[table] = (count, now)
    return result


def judge(candidates: Sequence[Candidate], since: datetime | None = None) -> Judgement:
    """``candidates`` 是同一个库的. ``since``: 用户确认过的那次变少的时间, 从它起重新算参照."""
    ordered = sorted(candidates, key=lambda c: (c.when, c.name))
    result = Judgement()
    reference: Candidate | None = None
    last_good: Candidate | None = None
    most: dict[str, tuple[int, Candidate]] = {}
    restarted = since is None
    for index, item in enumerate(ordered):
        if not restarted and since is not None and item.when >= since:
            reference, last_good, restarted = None, None, True
            most = {}
        tables: dict[str, tuple[int, int]] = {}
        missing: list[str] = []
        if reference is None:
            # 第一份没有参照: 没登记过的旧备份和后面相邻的一份比, 只认缺表和主表全空 (后面多是正常增长)
            later = None if item.registered else next(iter(ordered[index + 1 :]), None)
            if later is not None and later.version == item.version:
                missing = sorted(set(later.rows) - set(item.rows))
                tables = {
                    t: (later.rows[t], 0) for t in KEY_TABLES if later.rows.get(t, 0) > 0 and item.rows.get(t) == 0
                }
        else:
            if reference.version == item.version:
                missing = sorted(set(reference.rows) - set(item.rows))
            tables = _shrunk(reference.rows, item.rows)
            for table, (count, holder) in most.items():
                if table in item.rows and _lost_key(count, item.rows[table]):
                    tables[table] = (count, item.rows[table])
                    result.pins[holder.name] = Pin(item.when, {table: (count, item.rows[table])})
        if tables and last_good is not None:
            result.pins[last_good.name] = Pin(item.when, dict(tables))
        if missing:
            result.verdicts[item.name] = Verdict.BAD
            result.missing[item.name] = missing
            continue
        reference = item
        if tables:
            result.verdicts[item.name] = Verdict.REDUCED
            result.reduced[item.name] = tables
            continue
        result.verdicts[item.name] = Verdict.GOOD
        last_good = item
        for table in KEY_TABLES:
            if table in item.rows and item.rows[table] >= most.get(table, (0, item))[0]:
                most[table] = (item.rows[table], item)
    return result
