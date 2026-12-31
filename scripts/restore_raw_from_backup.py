"""把备份库里「现库已没有」的站点原始快照放回 ``metadata.raw`` (数据三层: 外部原始数据不因重刮失败而丢).

按片、按站比对备份库与现库: 备份里有某站快照 (含带语言的节点 ``site:lang``)、现库该片完全没有这个站, 就是候选.
再看现库里这部片**备份时间之后的全部** SCRAPE 任务 (不只最近一次) 给候选分类:

- ``excluded``: 该站在其中任一次刮削的 ``excluded_sources`` 里 (身份核对认定不是这部片, 删快照是有意的), **默认不恢复**,
  ``--include-excluded`` 才恢复;
- ``failed``: 该站在某次的 ``failed_sites`` 里 (登录墙 / 限流 / 超时 / 被拦截 / 查无此片), 恢复;
- ``not_queried``: 那些刮削都没有该站 (没查, 或旧版本整体替换 raw 时顺带丢的, 如旧 NFO 快照 ``local_nfo``), 恢复;
- ``no_task``: 备份之后没有这部片的刮削记录 (无从判断), **默认不恢复**, ``--include-no-task`` 才恢复.

恢复的快照原样放回, 另加内部键 ``_restored_from`` (``backup`` 备份文件名、``backup_at`` 备份时间、``restored_at``);
``MediaMetadata`` 反序列化会忽略它. 已存在的站点从不覆盖. 写入走项目 repository 的 ``add_raw_snapshots``: 一个写事务里读后写, 只合并 ``raw`` 一列, 不重算综合评分、不刷新 ``updated_at``. 有排队 / 运行中的刮削任务时拒绝写库.

默认只空跑: 只读打开两个库, 打印清单并在 ``--out-dir`` 写 CSV. ``--apply`` 才写库, 走 ``amane.db.script_writes``: 应用要先停掉
(脚本从头到尾持有独占锁), 要带 ``--operator`` 与 ``--approval`` (用户原话), 写前自动备份到库旁的 ``backups/``, 开写前与写完后
记进修改记录; 目标库须已迁移到最新版本.

用法::

    uv run python scripts/restore_raw_from_backup.py --db <amane.db> --backup <备份.bak> --out-dir <目录>
    uv run python scripts/restore_raw_from_backup.py --db <amane.db> --backup <备份.bak> --out-dir <目录> --apply --operator <名字> --approval "<用户原话>" [--sites javdb,dmm] [--include-excluded]
"""

import argparse
import asyncio
import csv
import json
import re
import sqlite3
import sys
from contextlib import closing, nullcontext
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from amane.db import Repository
from amane.db.script_writes import Gate, add_gate_arguments, gated_write, open_gate

RESTORED_MARK = "_restored_from"
_STAMP = re.compile(r"(\d{8}T\d{6}Z)")
_CSV_HEADER = ["metadata_id", "number", "site", "nodes", "class", "last_scrape_task", "reason"]


@dataclass(frozen=True)
class Candidate:
    metadata_id: int
    number: str
    site: str
    nodes: tuple[str, ...]
    kind: str  # excluded / failed / not_queried / no_task
    task_id: int | None
    reason: str


def _site(key: str) -> str:
    return key.split(":", 1)[0]


def backup_time(backup: Path) -> str:
    """备份时间: 取文件名里的 ``YYYYMMDDTHHMMSSZ`` (没有就用文件修改时间), ISO UTC."""
    match = _STAMP.search(backup.name)
    if match:
        return datetime.strptime(match.group(1), "%Y%m%dT%H%M%SZ").replace(tzinfo=UTC).isoformat()
    return datetime.fromtimestamp(backup.stat().st_mtime, UTC).isoformat()


def _load_raw(con: sqlite3.Connection) -> dict[int, tuple[str, dict[str, Any]]]:
    out: dict[int, tuple[str, dict[str, Any]]] = {}
    for mid, number, raw in con.execute("SELECT id, number, raw FROM metadata"):
        out[mid] = (number, json.loads(raw) if raw else {})
    return out


def _db_time(iso: str) -> str:
    """ISO 时间换成 ``tasks`` 表里的写法 (``YYYY-MM-DD HH:MM:SS.ffffff``, UTC), 以便按字符串比较."""
    return datetime.fromisoformat(iso).astimezone(UTC).strftime("%Y-%m-%d %H:%M:%S.%f")


def _scrapes_since(con: sqlite3.Connection, since: str) -> dict[int, list[tuple[int, dict[str, Any]]]]:
    """metadata_id -> 备份时间之后的**全部** SCRAPE 任务 (任务号升序, 结果). 排除、失败与没查都要看每一次, 不只看最近一次."""
    out: dict[int, list[tuple[int, dict[str, Any]]]] = {}
    for tid, result in con.execute(
        "SELECT id, result FROM tasks WHERE type = 'SCRAPE' AND result IS NOT NULL"
        " AND (started_at >= ? OR finished_at >= ?) ORDER BY id",
        (_db_time(since), _db_time(since)),
    ):
        try:
            data = json.loads(result)
        except ValueError:
            continue
        mid = data.get("metadata_id") if isinstance(data, dict) else None
        if isinstance(mid, int):
            out.setdefault(mid, []).append((tid, data))
    return out


def _open_current(db: Path, con: sqlite3.Connection | None) -> sqlite3.Connection:
    """现库的连接: 写库时用持锁的那个 (它的 ``close`` 不真关), 否则只读打开."""
    return con if con is not None else sqlite3.connect(f"file:{db.as_posix()}?mode=ro", uri=True)


def active_scrapes(db: Path, con: sqlite3.Connection | None = None) -> int:
    """现库里排队 / 运行中的 SCRAPE 任务数. 有就拒绝写库: 应用停着, 下次启动也会接着跑它们, 可能写同一份 raw."""
    with closing(_open_current(db, con)) as source:
        row = source.execute(
            "SELECT COUNT(*) FROM tasks WHERE type = 'SCRAPE' AND upper(status) IN ('QUEUED', 'RUNNING')"
        ).fetchone()
    return int(row[0])


def find_candidates(
    db: Path, backup: Path, *, sites: set[str] | None = None, con: sqlite3.Connection | None = None
) -> tuple[list[Candidate], dict[int, dict[str, Any]]]:
    """返回候选清单与「备份里各片的 raw」(供写入时取快照). 两个库都只读打开 (备份用 ``immutable=1``), 用完关闭."""
    since = backup_time(backup)
    with (
        closing(_open_current(db, con)) as cur,
        closing(sqlite3.connect(f"file:{backup.as_posix()}?immutable=1", uri=True)) as bak,
    ):
        now_raw, bak_raw = _load_raw(cur), _load_raw(bak)
        scrapes = _scrapes_since(cur, since)
    out: list[Candidate] = []
    for mid in sorted(bak_raw):
        number, old = bak_raw[mid]
        if mid not in now_raw or now_raw[mid][0].upper() != number.upper():
            continue  # 现库没有这个 id, 或 id 对应的已是别的番号 (合并 / 重建): 不碰
        have = {_site(k) for k in now_raw[mid][1]}
        grouped: dict[str, list[str]] = {}
        for key in old:
            if _site(key) not in have and (sites is None or _site(key) in sites):
                grouped.setdefault(_site(key), []).append(key)
        for site, nodes in sorted(grouped.items()):
            tasks = scrapes.get(mid, [])
            if not tasks:
                out.append(Candidate(mid, number, site, tuple(nodes), "no_task", None, ""))
                continue
            excluded = [
                (tid, str(e.get("reason", "")))
                for tid, r in tasks
                for e in r.get("excluded_sources", [])
                if _site(str(e.get("site", ""))) == site
            ]
            if excluded:
                out.append(Candidate(mid, number, site, tuple(nodes), "excluded", excluded[-1][0], excluded[-1][1]))
                continue
            failed = [
                (
                    tid,
                    next(
                        (
                            str(o.get("reason") or "")
                            for o in r.get("outcomes", [])
                            if _site(str(o.get("site"))) == site and o.get("outcome") == "failed"
                        ),
                        "",
                    ),
                )
                for tid, r in tasks
                if site in {_site(str(x)) for x in r.get("failed_sites", [])}
            ]
            if failed:
                out.append(Candidate(mid, number, site, tuple(nodes), "failed", failed[-1][0], failed[-1][1]))
            else:
                out.append(Candidate(mid, number, site, tuple(nodes), "not_queried", tasks[-1][0], ""))
    return out, {mid: raw for mid, (_, raw) in bak_raw.items()}


def write_csv(path: Path, rows: list[Candidate]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8-sig", newline="") as fh:
        writer = csv.writer(fh)
        writer.writerow(_CSV_HEADER)
        for c in rows:
            writer.writerow([c.metadata_id, c.number, c.site, "|".join(c.nodes), c.kind, c.task_id or "", c.reason])


def selected(candidates: list[Candidate], *, include_excluded: bool, include_no_task: bool) -> list[Candidate]:
    """默认只恢复有刮削记录、且没被身份核对排除的; 排除的与没有刮削记录的 (无从判断) 要显式参数才恢复."""
    return [
        c for c in candidates if (include_excluded or c.kind != "excluded") and (include_no_task or c.kind != "no_task")
    ]


async def apply_restore(
    gate: Gate, backup: Path, picks: list[Candidate], bak_raw: dict[int, dict[str, Any]]
) -> tuple[int, list[str]]:
    """经 ``Repository.add_raw_snapshots`` 逐片写回: 每片一个 ``BEGIN IMMEDIATE`` 写事务里先读后写, 只合并 ``raw`` 一列
    (不重算评分、不跑演员 / 分类同步、不刷新 ``updated_at``); 已有的站不覆盖. 返回 (放回的站数, 跳过说明)."""
    mark = {"backup": backup.name, "backup_at": backup_time(backup), "restored_at": datetime.now(UTC).isoformat()}
    by_meta: dict[int, list[Candidate]] = {}
    for c in picks:
        by_meta.setdefault(c.metadata_id, []).append(c)
    done = 0
    skipped: list[str] = []
    async with gate.engine() as engine:
        repo = Repository(engine)
        for mid, items in by_meta.items():
            snaps: dict[str, dict[str, Any]] = {}
            for c in items:
                for key in c.nodes:
                    snap = bak_raw[mid][key]
                    snaps[key] = {**snap, RESTORED_MARK: mark} if isinstance(snap, dict) else snap
            added = await repo.add_raw_snapshots(mid, snaps)
            done += len({_site(k) for k in added})
            skipped.extend(
                f"{mid} {c.number} {c.site}: 现库已有或影片不存在, 不覆盖"
                for c in items
                if not any(_site(k) == c.site for k in added)
            )
    return done, skipped


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--db", type=Path, required=True, help="现库 amane.db 路径")
    parser.add_argument("--backup", type=Path, required=True, help="备份库路径 (只读打开)")
    parser.add_argument("--out-dir", type=Path, required=True, help="CSV 输出目录")
    parser.add_argument("--sites", help="只处理这些站 (逗号分隔)")
    parser.add_argument("--include-excluded", action="store_true", help="连身份核对排除的站一并恢复 (默认不恢复)")
    parser.add_argument(
        "--include-no-task", action="store_true", help="连现库没有备份之后刮削记录的 (无从判断是否被排除) 一并恢复"
    )
    parser.add_argument("--apply", action="store_true", help="真的写库 (默认只空跑)")
    add_gate_arguments(parser)  # (fork, Q468)
    args = parser.parse_args(argv)
    params = ["--apply", f"--backup {args.backup.name}"]
    params += [f"--sites {args.sites}"] if args.sites else []
    flags = (("--include-excluded", args.include_excluded), ("--include-no-task", args.include_no_task))
    params += [flag for flag, on in flags if on]
    with (  # (fork, Q468) 不满足写库条件时什么都不做; 出 with 前一直持锁
        open_gate(
            args.db,
            script="restore_raw_from_backup",
            params=" ".join(params),
            operator=args.operator,
            approval=args.approval,
        )
        if args.apply
        else nullcontext()
    ) as gate:
        _run(args, gate)
    return 0


def _run(args: argparse.Namespace, gate: Gate | None) -> None:
    con = gate.connection if gate is not None else None
    if gate is not None and (busy := active_scrapes(args.db, con)) > 0:
        raise SystemExit(f"错误: 还有 {busy} 个排队 / 运行中的刮削任务; 等它们结束再恢复.")
    sites = {s.strip() for s in args.sites.split(",") if s.strip()} if args.sites else None
    candidates, bak_raw = find_candidates(args.db, args.backup, sites=sites, con=con)
    out_csv = args.out_dir / "restore_raw_candidates.csv"
    write_csv(out_csv, candidates)
    for kind in ("failed", "not_queried", "no_task", "excluded"):
        rows = [c for c in candidates if c.kind == kind]
        by_site: dict[str, int] = {}
        for c in rows:
            by_site[c.site] = by_site.get(c.site, 0) + 1
        print(f"{kind}: {len(rows)} 站次 {dict(sorted(by_site.items()))}")  # noqa: T201
    for c in candidates:
        if c.kind in ("failed", "excluded"):
            print(f"  {c.kind} {c.metadata_id} {c.number} {c.site} 任务{c.task_id} {c.reason}")  # noqa: T201
    print(f"CSV: {out_csv} ({len(candidates)} 行)")  # noqa: T201
    picks = selected(candidates, include_excluded=args.include_excluded, include_no_task=args.include_no_task)
    if gate is None:
        print(f"空跑; 加 --apply 才写库 (将恢复 {len(picks)} 站次)")  # noqa: T201
        return
    if not picks:
        print("没有要放回的站, 没有写库")  # noqa: T201
        return
    with gated_write(gate) as log:
        done, skipped = asyncio.run(apply_restore(gate, args.backup, picks, bak_raw))
        log.notes += [f"放回 {done} 站次", f"跳过 {len(skipped)}"]
    print(f"已放回 {done} 站次, 跳过 {len(skipped)}")  # noqa: T201
    for line in skipped:
        print(f"  跳过: {line}")  # noqa: T201


if __name__ == "__main__":
    sys.exit(main())
