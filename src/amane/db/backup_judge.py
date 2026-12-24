"""(fork) 同一个库的几份备份之间比行数: 哪些完整、哪些内容变少, 以及要钉住哪一份. 纯计算.

表分两档: ``NOISE_TABLES`` 里的 (队列、日志、缓存、计数) 清空属于正常, 只记录; 其余 (含没见过的新表) 是主表,
只有主表变少才算内容变少、才钉住. 主表的判法:

- 和参照 (时间在前最近的一份) 比: 变空、少一半以上、整张没了; ``KEY_TABLES`` 少 5% 以上.
  这样判出的备份记为内容变少, 钉住变少之前最后一份好备份.
- 和这张表的历史最大行数比: 少 5% 以上且不少于 ``MIN_LOST_ROWS`` 行时, 钉住最大那次 (或离它最近) 的好备份
  并提醒, 不改后面备份的判定.
用户确认过的表, 之前的备份不再拿来比 (``ignore``), 历史最大从确认时的行数重新记.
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
        "tasks": "任务队列与记录, 清理任务会删旧的",
        "task_groups": "任务分组, 随任务删",
        "task_links": "任务与影片的关联, 随任务删",
        "budget_retry_attempts": "额度重试的计数",
        "actor_site_retries": "演员站点补抓队列",
        "actor_site_backfills": "演员站点补抓排队记录, 可由程序重排",
        "rescue_failures": "待补抓的失败队列, 补到就结案删行",
        "rescue_site_health": "站点连续失败计数",
        "review_rejudge_previews": "重审预估的缓存, 24 小时过期",
        "online_checks": "联网补查问过没有的缓存",
        "organize_intents": "整理进行中的意图, 做完即删",
        "cloud115_jobs": "115 后台任务队列",
        "cloud115_job_state": "115 后台任务的运行状态",
    },
    "sources.db": {
        "fetch_attempts": "请求尝试日志",
        "resource_fetches": "资源下载记录日志",
        "purge_log": "清理日志",
    },
    "lineage.db": {"recompute_runs": "重算任务的运行日志"},
    "performer-lists.db": {"list_runs": "名单抓取的运行日志"},
}
"""清空属于正常的表: ``{库名: {表名: 理由}}``. 不在这里的都按主表对待."""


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
    """``{表: (变少前行数, 变少后行数)}``."""


@dataclass(frozen=True)
class High:
    """一张主表的历史最大行数."""

    count: int
    name: str
    when: datetime


def merge_pin(old: Pin | None, new: Pin) -> Pin:
    """同一份的钉子合并: 时间取最早, 表取并集, 变少前保留最早记的, 变成多少取最新的."""
    if old is None:
        return new
    tables = dict(old.tables)
    for table, (before, after) in new.tables.items():
        tables[table] = (tables[table][0] if table in tables else before, after)
    return Pin(min(old.at, new.at), tables)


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


def judge(
    candidates: Sequence[Candidate],
    *,
    noise: Collection[str] = (),
    ignore: Mapping[str, Collection[str]] | None = None,
    highs: Mapping[str, High] | None = None,
    removed: Collection[str] = (),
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
    goods: list[Candidate] = []

    def pin(name: str, at: datetime, table: str, before: int, after: int) -> None:
        if name not in ignore.get(table, ()):
            result.pins[name] = merge_pin(result.pins.get(name), Pin(at, {table: (before, after)}))

    for index, item in enumerate(ordered):
        lost: dict[str, tuple[int, int]] = {}
        quiet: dict[str, tuple[int, int]] = {}
        for table, (before, source) in list(reference.items()):
            if table in item.rows:
                after = item.rows[table]
                gone = False
            else:
                after, gone = 0, True
                if table in removed and source.version and item.version and source.version != item.version:
                    del reference[table]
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
                    if table not in noise and count > 0 and (table not in item.rows or item.rows[table] == 0):
                        lost[table] = (count, 0)
        # 历史最大: 只钉住和提醒, 不改这份的判定 (否则确认之前后面每一份都算变少, 清理就停了)
        for table in sorted(set(result.highs) | set(computed)):
            if table in noise or item.name in ignore.get(table, ()):
                continue
            seen = [h for h in (result.highs.get(table), computed.get(table)) if h is not None and h.when < item.when]
            if not seen:
                continue
            high = max(seen, key=lambda h: h.count)
            after = item.rows.get(table, 0)
            if table not in item.rows and table in removed:
                continue
            if _lost_fraction(high.count, after) and high.count - after >= MIN_LOST_ROWS:
                holder = high.name
                if holder not in names:
                    near = [c for c in goods if c.name not in ignore.get(table, ())]
                    holder = min(near, key=lambda c: abs(c.when - high.when)).name if near else ""
                if holder:
                    pin(holder, item.when, table, high.count, after)
        for table, (before, after) in lost.items():
            last = next((c for c in reversed(goods) if c.name not in ignore.get(table, ())), None)
            if last is not None:
                pin(last.name, item.when, table, before, after)
        for table in lost:
            if table not in item.rows:
                reference.pop(table, None)
        for table, count in item.rows.items():
            if item.name not in ignore.get(table, ()):
                reference[table] = (count, item)
        if quiet:
            result.noise[item.name] = quiet
        if lost:
            result.verdicts[item.name] = Verdict.REDUCED
            result.reduced[item.name] = lost
            continue
        result.verdicts[item.name] = Verdict.GOOD
        goods.append(item)
        for table, count in item.rows.items():
            if table in noise or item.name in ignore.get(table, ()):
                continue
            if table not in computed or count >= computed[table].count:
                computed[table] = High(count, item.name, item.when)
    for table, high in computed.items():
        if table not in result.highs or high.count >= result.highs[table].count:
            result.highs[table] = high
    return result
