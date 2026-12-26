"""(fork) 同一个库的几份备份之间比行数: 哪些完整、哪些内容变少, 以及要钉住哪一份. 纯计算.

表分两档: ``NOISE_TABLES`` 里的 (队列、日志、缓存、计数) 清空属于正常, 只记录; 其余 (含没见过的新表) 是主表,
只有主表变少才算内容变少、才钉住. 主表的判法:

- 和参照 (时间在前最近的一份) 比: 变空、少一半以上、整张没了; ``KEY_TABLES`` 少 5% 以上.
  这样判出的备份记为内容变少, 钉住变少之前最后一份好备份.
- 和这张表的历史最大行数比: 少 5% 以上且不少于 ``MIN_LOST_ROWS`` 行时, 钉住最大那次 (或离它最近) 的好备份
  并提醒, 不改后面备份的判定.
用户确认过的表, 之前的备份不再拿来比 (``ignore``), 历史最大从确认时的行数重新记.
影片、媒体文件、演员另按条目比 (``by_entry``, 见 ``backup_entries``), 这里只看一次少一半以上或变空: 有删除记录也钉住.
"""

from __future__ import annotations

from collections.abc import Collection, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime
from enum import StrEnum

KEY_TABLES = ("metadata", "media_files", "actors", "snapshots")
"""影片、媒体文件、演员、来源快照: 比参照少 5% 以上就算变少."""
MIN_LOST_ROWS = 20
"""按历史最大判时, 少的行数还要到这么多."""

NOISE_TABLES: dict[str, dict[str, str]] = {
    "amane.db": {
        "tasks": "清理任务按期删旧任务",
        "task_groups": "随任务删",
        "task_links": "随任务删",
        "actor_site_retries": "抓到或放弃就删行",
        "review_rejudge_previews": "24 小时过期就删",
        "online_checks": "缺项补齐就删行",
        "organize_intents": "整理做完即删",
        "cloud115_files": "115 盘点出来的索引, 重新盘点能补全 (手动标的另存 cloud115_marks)",
    },
}
"""程序自己会删行、清空属于正常的表: ``{库名: {表名: 理由}}``. 只追加、从不删行的表不能进."""

FILLED_COLUMNS = {
    "metadata": ("title", "plot", "release", "studio", "series"),
    "actors": ("birthday", "height", "overview", "image_urls"),
}
"""另数这些字段有值的行数 (记作 ``<表>#<列>``), 和行数一样比: 整批清空时行数不变."""


class Verdict(StrEnum):
    GOOD = "good"
    REDUCED = "reduced"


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
    """钉住的备份: 不占名额、不清, 直到这些表的变少被逐张确认."""

    at: datetime
    """最早发现变少的那份备份的时间."""
    tables: dict[str, tuple[int, int]]
    """``{表: (变少前行数, 变少后行数)}``; ``<表>~lost`` 是按条目比出的无故不见."""
    items: tuple[str, ...] = ()
    """无故不见的条目 (最多列 20 个)."""
    quiet: bool = False
    """只钉住、不提醒."""
    recorded: int = 0
    """影片等一次少一半以上时, 其中有删除记录的条数."""


@dataclass(frozen=True)
class High:
    """一张主表的历史最大行数."""

    count: int
    name: str
    when: datetime
    rows: int = 0
    """``表#列`` 的: 那时这张表一共多少行 (那份备份清走之后也要能算)."""


def merge_pin(old: Pin | None, new: Pin) -> Pin:
    """同一份的钉子合并: 时间取最早, 表取并集, 变少前保留最早记的, 变成多少取最新的."""
    if old is None:
        return new
    tables = dict(old.tables)
    for table, (before, after) in new.tables.items():
        tables[table] = (tables[table][0] if table in tables else before, after)
    items = tuple(dict.fromkeys((*old.items, *new.items)))[:20]
    return Pin(min(old.at, new.at), tables, items, old.quiet and new.quiet, max(old.recorded, new.recorded))


@dataclass
class Judgement:
    verdicts: dict[str, Verdict] = field(default_factory=dict)
    pins: dict[str, Pin] = field(default_factory=dict)
    reduced: dict[str, dict[str, tuple[int, int]]] = field(default_factory=dict)
    noise: dict[str, dict[str, tuple[int, int]]] = field(default_factory=dict)
    """队列、日志类表的清空: 只记录."""
    highs: dict[str, High] = field(default_factory=dict)


def _lost_fraction(before: int, after: int) -> bool:
    return before > 0 and (before - after) * 20 >= before


def _halved(before: int, after: int) -> bool:
    return before > 0 and (after == 0 or after * 2 < before)


def _table_rows(key: str, rows: Mapping[str, int]) -> int:
    return rows.get(key.partition("#")[0], 0)


def dropped_column(key: str, rows: Mapping[str, int]) -> bool:
    """``表#列``: 表还在、这一份没数这一列 (库结构改名或删掉了它, 或那时还没数), 没法比."""
    table, separator, _ = key.partition("#")
    return bool(separator) and key not in rows and table in rows


def _without_deleted_rows(key: str, after: int, rows_before: int, now: Mapping[str, int]) -> int:
    """``表#列`` 比的是字段被清空: 整行删掉带走的值不算 (删行另有规则)."""
    return after + max(0, rows_before - _table_rows(key, now)) if "#" in key else after


def judge(
    candidates: Sequence[Candidate],
    *,
    noise: Collection[str] = (),
    ignore: Mapping[str, Collection[str]] | None = None,
    highs: Mapping[str, High] | None = None,
    removed: Collection[str] = (),
    by_entry: Collection[str] = (),
) -> Judgement:
    """``candidates`` 是同一个库的.

    ``ignore``: ``{表: 不再拿来比的备份名}`` (用户确认过). ``highs``: 记下的历史最大.
    ``removed``: 迁移脚本里写明删掉或改名的表, 库版本不同时不见了不算变少.
    """
    ignore = ignore or {}
    ordered = sorted(candidates, key=lambda c: (c.when, c.name))
    names = {c.name for c in ordered}
    result = Judgement(highs=dict(highs or {}))
    computed: dict[str, High] = {}
    reference: dict[str, tuple[int, Candidate]] = {}
    goods: dict[str, list[Candidate]] = {}
    """``{表: 这张表没变少的备份}``; 按表挑, 一张表变少不连累别的表."""

    def pin(name: str, at: datetime, table: str, before: int, after: int) -> None:
        if name not in ignore.get(table, ()):
            result.pins[name] = merge_pin(result.pins.get(name), Pin(at, {table: (before, after)}))

    for index, item in enumerate(ordered):
        lost: dict[str, tuple[int, int]] = {}
        quiet: dict[str, tuple[int, int]] = {}
        for table, (before, source) in list(reference.items()):
            if dropped_column(table, item.rows):
                del reference[table]
                continue
            if table in item.rows:
                after = item.rows[table]
                gone = False
            else:
                after, gone = 0, True
                if table in removed and source.version and item.version and source.version != item.version:
                    del reference[table]
                    continue
            after = _without_deleted_rows(table, after, _table_rows(table, source.rows), item.rows)
            if table in by_entry and not _halved(before, after):  # 影片等按条目比, 行数只看一次大批不见
                continue
            if table in noise:
                if _halved(before, after):
                    quiet[table] = (before, after)
                continue
            if (
                (gone and before > 0)
                or _halved(before, after)
                or (table in KEY_TABLES and _lost_fraction(before, after))
            ):
                lost[table] = (before, after)
        if index == 0 and not item.registered and len(ordered) > 1:
            # 没登记过的最早一份没有参照: 和后面相邻的一份比, 只认缺表和主表全空 (后面多是正常增长)
            later = ordered[1]
            if later.version == item.version:
                for table, count in later.rows.items():
                    if (
                        table not in noise
                        and table not in by_entry
                        and count > 0
                        and (table not in item.rows or item.rows[table] == 0)
                    ):
                        lost[table] = (count, 0)
        # 历史最大: 只钉住和提醒, 不改这份的判定 (否则确认之前后面每一份都算变少, 清理就停了)
        for table in sorted(set(result.highs) | set(computed)):
            if (
                table in noise
                or table in by_entry
                or item.name in ignore.get(table, ())
                or dropped_column(table, item.rows)
            ):
                continue
            seen = [h for h in (result.highs.get(table), computed.get(table)) if h is not None and h.when < item.when]
            if not seen:
                continue
            high = max(seen, key=lambda h: h.count)
            after = item.rows.get(table, 0)
            after = _without_deleted_rows(table, after, high.rows, item.rows)
            if table not in item.rows and table in removed:
                continue
            fewer = high.count - after
            if _lost_fraction(high.count, after) and fewer >= MIN_LOST_ROWS:
                holder = high.name
                if holder not in names:
                    near = [c for c in goods.get(table, []) if c.name not in ignore.get(table, ())]
                    holder = min(near, key=lambda c: abs(c.when - high.when)).name if near else ""
                if holder:
                    pin(holder, item.when, table, high.count, after)
        for table, (before, after) in lost.items():
            last = next((c for c in reversed(goods.get(table, [])) if c.name not in ignore.get(table, ())), None)
            if last is not None:
                pin(last.name, item.when, table, before, after)
        for table in lost:
            if table not in item.rows:
                reference.pop(table, None)
        for table, count in item.rows.items():
            if item.name not in ignore.get(table, ()):
                reference[table] = (count, item)
        for table, count in item.rows.items():
            if table in noise or table in lost:
                continue
            goods.setdefault(table, []).append(item)
            if item.name not in ignore.get(table, ()) and (table not in computed or count >= computed[table].count):
                computed[table] = High(count, item.name, item.when, _table_rows(table, item.rows))
        if quiet:
            result.noise[item.name] = quiet
        if lost:
            result.verdicts[item.name] = Verdict.REDUCED
            result.reduced[item.name] = lost
            continue
        result.verdicts[item.name] = Verdict.GOOD
    for table, high in computed.items():
        if table not in result.highs or high.count >= result.highs[table].count:
            result.highs[table] = high
    return result
