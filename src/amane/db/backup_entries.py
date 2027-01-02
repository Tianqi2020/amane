"""(fork) 影片、媒体文件、演员按条目比: 只看总行数时, 每天丢几条或边丢边加都看不出来.

每份备份旁另存一份编号清单 ``<备份>.ids.gz``. 之前的备份里有、最新一份里没有、又查不到删除记录的,
就是「无故不见」: 保证留着的备份里至少有一份还有它; 累计到 ``TOTAL`` 条或一次超过 ``STEP`` 条时提醒.
"""

from __future__ import annotations

import gzip
import hashlib
import json
import sqlite3
import zlib
from collections.abc import Callable, Collection, Mapping, Sequence
from contextlib import closing
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from itertools import pairwise
from pathlib import Path

from ..sources.safeopen import sqlite_uri
from .backup_files import write_atomic
from .backup_judge import Pin, merge_pin

SUFFIX = ".ids.gz"
TOTAL = 20
STEP = 5
_QUERIES = {
    "metadata": "SELECT {film}, number FROM metadata",
    "media_files": "SELECT {key}, path FROM media_files",
    "actors": "SELECT {key}, name FROM actors",
}
TABLES = tuple(_QUERIES)
type Entries = dict[str, dict[str, str]]


def entry_key(row_id: object, created_at: object) -> str:
    """编号会重发: 编号和创建时间都相同才算同一条."""
    return f"{row_id}@{str(created_at or '')[:19].replace('T', ' ')}"


def film_key(number: object, variant: object) -> str:
    """影片按番号加版本认: 同番号的两个版本是两部."""
    return f"{number}|{variant}" if variant else str(number)


def as_time(value: object) -> datetime | None:
    """ISO 时刻 (没写时区的按 UTC); 读不懂返回 ``None``."""
    try:
        parsed = datetime.fromisoformat(str(value))
    except ValueError:
        return None
    return parsed.replace(tzinfo=UTC) if parsed.tzinfo is None else parsed.astimezone(UTC)


_CLOCK_SLACK = timedelta(hours=1)
"""备份的时刻取自文件名, 记录的时刻是动手前; 合并、删除大批做时两边能差出一阵."""


@dataclass
class Removals:
    """有据可查的删除. 删过又加回来的会再丢一次, 所以带时间: 最后一次见到之后才记的才算."""

    removed: dict[str, dict[str, datetime]] = field(default_factory=dict)
    """``{表: {条目: 最后一次记下的时间}}``."""
    discarded: dict[str, datetime] = field(default_factory=dict)
    """弃置包里的影片与打包时间; 同样只认最后一次见到之后打的包: 弃置过又加回来的, 再丢一样认得出."""

    def add(self, table: str, item: str, at: datetime | None) -> None:
        if at is not None:
            known = self.removed.setdefault(table, {})
            known[item] = max(at, known.get(item, at))

    def explains(self, table: str, item: str, last_seen: datetime) -> bool:
        at = self.removed.get(table, {}).get(item)
        if at is not None and at + _CLOCK_SLACK >= last_seen:
            return True
        packed = self.discarded.get(item) if table == "metadata" else None
        return packed is not None and packed + _CLOCK_SLACK >= last_seen


def sidecar(backup: Path) -> Path:
    return backup.with_name(backup.name + SUFFIX)


def _open(database: Path) -> sqlite3.Connection:
    wal = database.with_name(database.name + "-wal")
    extra = "" if wal.is_file() and wal.stat().st_size else "&immutable=1"  # 不在备份旁留文件
    return sqlite3.connect(sqlite_uri(database, "ro") + extra, uri=True)


def _rows(conn: sqlite3.Connection, query: str) -> list[tuple]:
    try:
        return conn.execute(query).fetchall()
    except sqlite3.OperationalError:
        return []


def read_entries(database: Path) -> Entries:
    """打开的库里这三张表的条目 (没有那张表就没有这一项), 加上判「是否并给了别人」要用的几项."""
    found: Entries = {}
    with closing(_open(database)) as conn:
        for table, query in _QUERIES.items():
            columns = {r[1] for r in conn.execute(f"PRAGMA table_info({table})")}
            key = (
                "id || '@' || substr(replace(created_at, 'T', ' '), 1, 19)" if "created_at" in columns else "id || '@'"
            )
            film = (
                "number || CASE WHEN variant != '' THEN '|' || variant ELSE '' END"
                if "variant" in columns
                else "number"
            )
            try:
                found[table] = {str(k): str(label) for k, label in conn.execute(query.format(key=key, film=film))}
            except sqlite3.OperationalError:
                continue
        if "actors" in found:
            found.update(_actor_facts(conn, {k.partition("@")[0]: k for k in found["actors"]}))
    return found


def _actor_facts(conn: sqlite3.Connection, keys: Mapping[str, str]) -> Entries:
    """挂着的影片、生日、各站编号、别名, 和合并记录里被并掉的名字."""
    facts: dict[str, dict] = {key: {"films": [], "sites": {}, "aliases": [], "birthday": ""} for key in keys.values()}

    def of(actor: object) -> dict | None:
        return facts.get(keys.get(str(actor), ""))

    for actor, number in _rows(
        conn, "SELECT x.actor_id, m.number FROM metadata_actors x JOIN metadata m ON m.id = x.metadata_id"
    ):
        if fact := of(actor):
            fact["films"].append(str(number))
    for actor, birthday in _rows(conn, "SELECT id, birthday FROM actors"):
        if fact := of(actor):
            fact["birthday"] = str(birthday or "")
    for actor, site, person in _rows(conn, "SELECT actor_id, site, site_person_id FROM actor_site_ids"):
        if fact := of(actor):
            fact["sites"][str(site)] = str(person)
    for actor, name in _rows(conn, "SELECT actor_id, name FROM actor_aliases"):
        if fact := of(actor):
            fact["aliases"].append(str(name))
    merged: dict[str, str] = {}
    query = (
        "SELECT names, decided_canonical, decided_at FROM facet_dedup_reviews "
        "WHERE lower(kind) = 'actor' AND lower(status) IN ('merged', 'auto_merged')"
    )
    for names, kept, decided in _rows(conn, query):
        try:
            for name in {str(n) for n in json.loads(names)} - {str(kept)}:
                merged[name] = max(merged.get(name, ""), str(decided or ""))
        except ValueError, TypeError:
            continue
    return {
        "actor_facts": {key: json.dumps(value, ensure_ascii=False) for key, value in facts.items()},
        "merged_names": merged,
    }


class Merges:
    """不在了的演员算不算「已合并」, 按最新那份备份判."""

    def __init__(self, newest: Entries) -> None:
        self._decided = {name: as_time(at) for name, at in newest.get("merged_names", {}).items()}
        self._films = set(newest.get("metadata", {}).values())
        self._by_alias: dict[str, list[dict]] = {}
        for raw in newest.get("actor_facts", {}).values():
            person = json.loads(raw)
            for alias in person["aliases"]:
                self._by_alias.setdefault(alias, []).append(person)

    def explain(self, name: str, facts: str | None, last_seen: datetime) -> bool:
        """最后一次见到之后定的合并; 或名字成了某人的别名且名下在库的片全挂着那个人、资料不矛盾."""
        decided = self._decided.get(name)
        if decided is not None and decided + _CLOCK_SLACK >= last_seen:
            return True
        candidates = self._by_alias.get(name)
        if facts is None or not candidates:
            return False
        gone = json.loads(facts)
        mine = set(gone["films"]) & self._films
        return bool(mine) and any(
            mine <= set(other["films"])
            and not (gone["birthday"] and other["birthday"] and gone["birthday"] != other["birthday"])
            and all(other["sites"].get(site, person) == person for site, person in gone["sites"].items())
            for other in candidates
        )


def export_lost(backup: Path, actor_keys: Collection[str], dest: Path) -> Path | None:
    """无故不见的演员在那份备份里的原行 (本人、别名、影片关联、审核行), 存成人工数据小文件, 同样留一年."""
    ids = sorted(int(k.partition("@")[0]) for k in actor_keys)
    if not ids:
        return None
    marks = ",".join("?" * len(ids))
    found: dict[str, list[dict]] = {}
    with closing(_open(backup)) as conn:
        conn.row_factory = sqlite3.Row
        for table, column in (
            ("actors", "id"),
            ("actor_aliases", "actor_id"),
            ("metadata_actors", "actor_id"),
            ("actor_field_reviews", "actor_id"),
        ):
            try:
                rows = conn.execute(f"SELECT * FROM {table} WHERE {column} IN ({marks})", ids).fetchall()
            except sqlite3.OperationalError:
                continue
            found[table] = [dict(row) for row in rows]
    body = json.dumps(found, ensure_ascii=False, sort_keys=True, default=str).encode("utf-8")
    target = dest / f"manual-lost-{hashlib.sha256(body).hexdigest()[:12]}.json.gz"
    if not target.exists():
        write_atomic(target, gzip.compress(body))
    return target


def save_entries(backup: Path) -> Entries:
    entries = read_entries(backup)
    write_atomic(sidecar(backup), gzip.compress(json.dumps(entries, ensure_ascii=False).encode("utf-8")))
    return entries


def load_entries(backup: Path) -> Entries | None:
    """读清单; 没有或读不懂返回 ``None``."""
    try:
        data = json.loads(gzip.decompress(sidecar(backup).read_bytes()))
        return {str(t): {str(k): str(v) for k, v in rows.items()} for t, rows in data.items()}
    except OSError, ValueError, AttributeError, EOFError, zlib.error:
        return None


def lost_pins(
    backups: Sequence[tuple[str, datetime, Entries]],
    removals: Removals,
    ignore: Mapping[str, Collection[str]],
    export: Callable[[str, list[str]], None] | None = None,
) -> dict[str, Pin]:
    """``backups`` 是同一个库的 (名字, 时间, 清单). 返回要钉住的; ``ignore`` 的键是 ``<表>~lost``."""
    ordered = sorted(backups, key=lambda b: (b[1], b[0]))
    pins: dict[str, Pin] = {}
    if len(ordered) < 2:
        return pins
    for table in TABLES:
        key = f"{table}~lost"
        series = [b for b in ordered if table in b[2] and b[0] not in ignore.get(key, ())]
        if len(series) < 2:
            continue
        newest = series[-1][2]
        first: dict[str, int] = {}
        """条目最早在哪一份里: 挑能顶几条就顶几条时用."""
        last: dict[str, int] = {}
        for index, (_, _, entries) in enumerate(series[:-1]):
            for item in entries[table].keys() - newest[table].keys():
                first.setdefault(item, index)
                last[item] = index
        merges = Merges(newest) if table == "actors" and last else None
        for item, index in list(last.items()):
            _, seen, entries = series[index]
            if removals.explains(table, item, seen) or (
                merges is not None
                and merges.explain(entries[table][item], entries.get("actor_facts", {}).get(item), seen)
            ):
                del last[item]
        if not last:
            continue
        step = max(len((a[2][table].keys() - b[2][table].keys()) & last.keys()) for a, b in pairwise(series))
        quiet = len(last) < TOTAL and step <= STEP
        left = sorted(last, key=lambda i: (last[i], i))
        while left:  # 一份能顶几条就顶几条
            at = last[left[0]]
            name, _, entries = series[at]
            rows = entries[table]
            covered = [i for i in left if first[i] <= at and i in rows]
            labels = tuple(rows[i] for i in covered[:20])
            if table == "actors" and export is not None:
                export(name, covered)
            pin = Pin(series[at + 1][1], {key: (len(rows), len(rows) - len(covered))}, labels, quiet)
            pins[name] = merge_pin(pins.get(name), pin)
            done = set(covered)
            left = [i for i in left if i not in done]
    return pins


def only_here(
    name: str,
    seen: datetime,
    entries: Entries,
    kept: Sequence[tuple[datetime, Entries]],
    removals: Removals,
    ignore: Mapping[str, Collection[str]],
) -> list[str]:
    """这一份独有、又没有据可查的条目: 真删它之前必须是空的. ``kept``: 留着的备份 (时间, 清单)."""
    found: list[str] = []
    if not kept:
        return ["*"]
    newest = max(kept, key=lambda k: k[0])[1]
    for table in TABLES:
        if table not in entries or name in ignore.get(f"{table}~lost", ()):
            continue
        rest = entries[table].keys() - set().union(*(e.get(table, {}).keys() for _, e in kept))
        merges = Merges(newest) if table == "actors" and rest else None
        found.extend(
            entries[table][item]
            for item in sorted(rest)
            if not removals.explains(table, item, seen)
            and not (
                merges is not None
                and merges.explain(entries[table][item], entries.get("actor_facts", {}).get(item), seen)
            )
        )
    return found


def recorded_count(table: str, before: Entries, after: Entries, removals: Removals, seen: datetime) -> int:
    """从 ``before`` 到 ``after`` 不见了的条目里有据可查的条数."""
    gone = before.get(table, {}).keys() - after.get(table, {}).keys()
    return sum(removals.explains(table, item, seen) for item in gone)
