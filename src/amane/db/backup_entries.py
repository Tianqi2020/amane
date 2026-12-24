"""(fork) 影片、媒体文件、演员按条目比: 只看总行数时, 每天丢几条或边丢边加都看不出来.

每份备份旁另存一份编号清单 ``<备份>.ids.gz``. 之前的备份里有、最新一份里没有、又查不到删除记录的,
就是「无故不见」: 保证留着的备份里至少有一份还有它; 累计到 ``TOTAL`` 条或一次超过 ``STEP`` 条时提醒.
"""

from __future__ import annotations

import gzip
import hashlib
import json
import sqlite3
from collections.abc import Callable, Collection, Mapping, Sequence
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
    "media_files": "SELECT {key}, path FROM media_files",
    "actors": "SELECT {key}, name FROM actors",
}
_TABLES = tuple(_QUERIES)
type Entries = dict[str, dict[str, str]]


def entry_key(row_id: object, created_at: object) -> str:
    """编号会重发: 编号和创建时间都相同才算同一条."""
    return f"{row_id}@{str(created_at or '')[:19].replace('T', ' ')}"


def sidecar(backup: Path) -> Path:
    return backup.with_name(backup.name + SUFFIX)


def _open(database: Path) -> sqlite3.Connection:
    wal = database.with_name(database.name + "-wal")
    mode = "mode=ro" if wal.is_file() and wal.stat().st_size else "mode=ro&immutable=1"  # 不在备份旁留文件
    return sqlite3.connect(f"{database.resolve().as_uri()}?{mode}", uri=True)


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
            try:
                found[table] = {str(k): str(label) for k, label in conn.execute(query.format(key=key))}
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
        "SELECT names, decided_canonical FROM facet_dedup_reviews "
        "WHERE lower(kind) = 'actor' AND lower(status) IN ('merged', 'auto_merged')"
    )
    for names, kept in _rows(conn, query):
        try:
            merged.update({str(n): "" for n in json.loads(names) if n != kept})
        except ValueError, TypeError:
            continue
    return {
        "actor_facts": {key: json.dumps(value, ensure_ascii=False) for key, value in facts.items()},
        "merged_names": merged,
    }


def merged_away(name: str, facts: str | None, newest: Entries, films: Collection[str]) -> bool:
    """不在了的演员算不算「已合并」: 有合并记录; 或名字成了某人的别名且她名下在库的片全挂着那个人、资料不矛盾.

    ``films``: 最新那份里还在的番号.
    """
    if name in newest.get("merged_names", {}):
        return True
    if facts is None:
        return False
    gone = json.loads(facts)
    mine = set(gone["films"]) & set(films)
    if not mine:
        return False
    for raw in newest.get("actor_facts", {}).values():
        other = json.loads(raw)
        if name not in other["aliases"] or not mine <= set(other["films"]):
            continue
        if gone["birthday"] and other["birthday"] and gone["birthday"] != other["birthday"]:
            continue
        if any(other["sites"].get(site, person) != person for site, person in gone["sites"].items()):
            continue
        return True
    return False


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
    dest.mkdir(parents=True, exist_ok=True)
    target = dest / f"manual-lost-{hashlib.sha256(body).hexdigest()[:12]}.json.gz"
    if not target.exists():
        part = target.with_name(target.name + ".part")
        part.write_bytes(gzip.compress(body))
        part.replace(target)
    return target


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
    export: Callable[[str, list[str]], None] | None = None,
) -> dict[str, Pin]:
    """``backups`` 是同一个库的 (名字, 时间, 清单). 返回要钉住的; ``ignore`` 的键是 ``<表>~lost``."""
    ordered = sorted(backups, key=lambda b: (b[1], b[0]))
    pins: dict[str, Pin] = {}
    if len(ordered) < 2:
        return pins
    for table in _TABLES:
        key = f"{table}~lost"
        series = [(n, at, e[table]) for n, at, e in ordered if table in e and n not in ignore.get(key, ())]
        if len(series) < 2:
            continue
        gone = set(recorded.get(table, ()))
        newest = series[-1][2]
        films = ordered[-1][2].get("metadata", {}).values()
        facts = [e.get("actor_facts", {}) for n, _, e in ordered if table in e and n not in ignore.get(key, ())]
        first: dict[str, int] = {}
        last: dict[str, int] = {}
        for index, (_, _, rows) in enumerate(series[:-1]):
            for item in rows.keys() - newest.keys() - gone:
                if table == "actors" and merged_away(rows[item], facts[index].get(item), ordered[-1][2], films):
                    continue
                first.setdefault(item, index)
                last[item] = index
        if not last:
            continue
        step = max(len((a[2].keys() - b[2].keys()) & last.keys()) for a, b in pairwise(series))
        quiet = len(last) < TOTAL and step <= STEP
        left = sorted(last, key=lambda i: (last[i], i))
        while left:  # 一份能顶几条就顶几条
            at = last[left[0]]
            name, _, rows = series[at]
            covered = [i for i in left if first[i] <= at and i in rows]
            labels = tuple(rows[i] for i in covered[:20])
            if table == "actors" and export is not None:
                export(name, covered)
            pin = Pin(series[at + 1][1], {key: (len(rows), len(rows) - len(covered))}, labels, quiet)
            pins[name] = merge_pin(pins.get(name), pin)
            done = set(covered)
            left = [i for i in left if i not in done]
    return pins
