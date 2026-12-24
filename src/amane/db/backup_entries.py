"""(fork) 影片、媒体文件、演员按条目比: 只看总行数时, 每天丢几条或边丢边加都看不出来.

每份备份旁另存一份编号清单 ``<备份>.ids.gz``. 之前的备份里有、最新一份里没有、又查不到删除记录的,
就是「无故不见」: 保证留着的备份里至少有一份还有它; 累计到 ``TOTAL`` 条或一次超过 ``STEP`` 条时提醒.
"""

from __future__ import annotations

import gzip
import json
import sqlite3
from collections.abc import Collection, Mapping, Sequence
from contextlib import closing
from datetime import datetime
from itertools import pairwise
from pathlib import Path

from .backup_judge import Pin, merge_pin

SUFFIX = ".ids.gz"
TOTAL = 20
STEP = 5
_QUERIES = {
    "metadata": "SELECT number, number FROM metadata",
    "media_files": "SELECT id, path FROM media_files",
    "actors": "SELECT id, name FROM actors",
}
type Entries = dict[str, dict[str, str]]


def sidecar(backup: Path) -> Path:
    return backup.with_name(backup.name + SUFFIX)


def read_entries(database: Path) -> Entries:
    """打开的库里这三张表的条目; 没有那张表或那几列就没有这一项."""
    found: Entries = {}
    wal = database.with_name(database.name + "-wal")
    mode = "mode=ro" if wal.is_file() and wal.stat().st_size else "mode=ro&immutable=1"  # 不在备份旁留文件
    with closing(sqlite3.connect(f"{database.resolve().as_uri()}?{mode}", uri=True)) as conn:
        for table, query in _QUERIES.items():
            try:
                found[table] = {str(key): str(label) for key, label in conn.execute(query)}
            except sqlite3.OperationalError:
                continue
    return found


def save_entries(backup: Path) -> None:
    entries = read_entries(backup)
    part = sidecar(backup).with_name(sidecar(backup).name + ".part")
    part.write_bytes(gzip.compress(json.dumps(entries, ensure_ascii=False).encode("utf-8")))
    part.replace(sidecar(backup))


def load_entries(backup: Path) -> Entries | None:
    """读清单; 没有或读不懂返回 ``None``."""
    try:
        data = json.loads(gzip.decompress(sidecar(backup).read_bytes()))
        return {str(t): {str(k): str(v) for k, v in rows.items()} for t, rows in data.items()}
    except OSError, ValueError, AttributeError, EOFError:
        return None


def lost_pins(
    backups: Sequence[tuple[str, datetime, Entries]],
    recorded: Mapping[str, Collection[str]],
    ignore: Mapping[str, Collection[str]],
) -> dict[str, Pin]:
    """``backups`` 是同一个库的 (名字, 时间, 清单). 返回要钉住的; ``ignore`` 的键是 ``<表>~lost``."""
    ordered = sorted(backups, key=lambda b: (b[1], b[0]))
    pins: dict[str, Pin] = {}
    if len(ordered) < 2:
        return pins
    for table in _QUERIES:
        key = f"{table}~lost"
        series = [(n, at, e[table]) for n, at, e in ordered if table in e and n not in ignore.get(key, ())]
        if len(series) < 2:
            continue
        gone = set(recorded.get(table, ()))
        newest = series[-1][2]
        if table == "actors":  # 名字成了别的演员的别名: 是并过去的 (删除记录之前的合并只有这个痕迹)
            merged = set(recorded.get("actor_aliases", ()))
            gone |= {key for _, _, rows in series for key, label in rows.items() if label in merged}
        first: dict[str, int] = {}
        last: dict[str, int] = {}
        for index, (_, _, rows) in enumerate(series[:-1]):
            for item in rows.keys() - newest.keys() - gone:
                first.setdefault(item, index)
                last[item] = index
        if not last:
            continue
        step = max(len(a[2].keys() - b[2].keys() - gone) for a, b in pairwise(series))
        quiet = len(last) < TOTAL and step <= STEP
        left = sorted(last, key=lambda i: (last[i], i))
        while left:  # 一份能顶几条就顶几条
            at = last[left[0]]
            name, _, rows = series[at]
            covered = [i for i in left if first[i] <= at and i in rows]
            labels = tuple(rows[i] for i in covered[:20])
            pin = Pin(series[at + 1][1], {key: (len(rows), len(rows) - len(covered))}, labels, quiet)
            pins[name] = merge_pin(pins.get(name), pin)
            done = set(covered)
            left = [i for i in left if i not in done]
    return pins
