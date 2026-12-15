"""(fork) 存量回填: 从历史刮削任务的结果 (``rescue_report``) 补记兜底站的失败记录与站点健康 (台账 Q214).

新代码在每次刮削结束时记 ``rescue_failures`` / ``rescue_site_health``; 这之前的失败只留在任务结果里. 本脚本按任务编号顺序重放
各任务的 ``rescue_report`` (同一部片同一站取最后一次; 站点连续失败数按任务顺序数), 得到与新代码同口径的记录, 不联网、不改任务与影片.
回填的失败行 ``source = 'backfill'``; 之后站点恢复 (连续失败达阈值后首次有答复) 时自动补抓照常触发.

默认只读预演 (打印每站未解决数、判为故障的站). ``--apply`` 写库 (只写这两张表, 先清掉上一次回填的 ``source='backfill'`` 行, 可重复执行);
``--revert`` 删除全部 ``source='backfill'`` 的行 (站点健康行由 ``--revert`` 一并删除重放得到的 ``backfill`` 之外的不动: 只删本脚本写入的 ——
健康行没有来源列, 所以 ``--apply`` 只在健康表里没有该站时才写, 还原只删 ``last_recovered_at`` 为空且 ``recovery_note`` 里标了 ``backfill`` 的行).
请先备份数据库 (或只在副本上跑); 库须已升级到含这两张表的版本.

用法::

    uv run python scripts/backfill_rescue_failures.py --db <amane.db> [--threshold 3]
    uv run python scripts/backfill_rescue_failures.py --db <amane.db> --apply
    uv run python scripts/backfill_rescue_failures.py --db <amane.db> --revert
"""

import argparse
import json
import sqlite3
import sys
from collections import Counter
from dataclasses import dataclass
from datetime import UTC, datetime

FAILED = {"failed", "timeout"}
ANSWERED = {"accepted", "unused", "discarded", "not_found"}
NO_REQUEST = {"cooldown"}
MARK = {"backfill": True}


@dataclass
class Failure:
    metadata_id: int
    site: str
    status: str
    reason: str | None
    task_id: int
    costar_only: bool
    when: str
    resolved: bool = False


@dataclass
class Health:
    consecutive: int = 0
    last_failure: str | None = None
    last_success: str | None = None
    faulty: bool = False


def replay(con: sqlite3.Connection, threshold: int) -> tuple[dict[tuple[int, str], Failure], dict[str, Health]]:
    failures: dict[tuple[int, str], Failure] = {}
    health: dict[str, Health] = {}
    rows = con.execute(
        "SELECT id, finished_at, result FROM tasks WHERE type = 'SCRAPE' AND status = 'DONE' "
        "AND json_extract(result, '$.rescue_report') IS NOT NULL ORDER BY id"
    )
    for task_id, finished_at, text in rows:
        try:
            result = json.loads(text)
        except TypeError, ValueError:
            continue
        meta_id = result.get("metadata_id")
        if not isinstance(meta_id, int):
            continue
        for entry in result.get("rescue_report") or ():
            status, site = str(entry.get("status")), str(entry.get("site", "")).split(":", 1)[0]
            if status not in FAILED and status not in ANSWERED:
                continue
            when = str(finished_at)
            h = health.setdefault(site, Health())
            if status in FAILED:
                reason = entry.get("reason")
                failures[(meta_id, site)] = Failure(
                    meta_id, site, status, reason, task_id, entry.get("triggers") == ["costar_gap"], when
                )
                if reason in NO_REQUEST:
                    continue
                h.consecutive += 1
                h.last_failure = when
                h.faulty = h.faulty or h.consecutive >= threshold
            else:
                found = failures.get((meta_id, site))
                if found is not None:
                    found.resolved = True
                if h.faulty:
                    h.faulty = False
                h.consecutive = 0
                h.last_success = when
    return failures, health


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--db", required=True)
    parser.add_argument("--threshold", type=int, default=3)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--apply", action="store_true")
    mode.add_argument("--revert", action="store_true")
    args = parser.parse_args()
    writing = args.apply or args.revert
    uri = f"file:{args.db}?mode={'rw' if writing else 'ro'}"
    con = sqlite3.connect(uri, uri=True)
    try:
        con.execute("SELECT 1 FROM rescue_failures LIMIT 1")
    except sqlite3.OperationalError:
        if writing:
            print("库还没升级到含 rescue_failures 表的版本: 先升级再跑", file=sys.stderr)  # noqa: T201
            return 2
    if args.revert:
        removed = con.execute("DELETE FROM rescue_failures WHERE source = 'backfill'").rowcount
        health = con.execute(
            "DELETE FROM rescue_site_health WHERE json_extract(recovery_note, '$.backfill') = 1"
        ).rowcount
        con.commit()
        print(f"已还原: 删除回填的失败行 {removed} 条、站点健康行 {health} 条")  # noqa: T201
        return 0
    failures, health = replay(con, args.threshold)
    open_rows = [f for f in failures.values() if not f.resolved]
    live_ids = {r[0] for r in con.execute("SELECT id FROM metadata")}
    open_rows = [f for f in open_rows if f.metadata_id in live_ids]
    per_site = Counter(f.site for f in open_rows)
    print(f"重放出失败记录 {len(failures)} 条, 其中未解决且影片仍在库 {len(open_rows)} 条")  # noqa: T201
    for site, count in per_site.most_common():
        h = health.get(site, Health())
        reasons = Counter(f.reason or f.status for f in open_rows if f.site == site)
        print(  # noqa: T201
            f"  {site}: 未解决 {count}, 末尾连续失败 {h.consecutive}, {'故障中' if h.faulty else '正常'}, 原因 {dict(reasons)}"
        )
    if not args.apply:
        return 0
    now = datetime.now(UTC).isoformat(sep=" ")
    con.execute("DELETE FROM rescue_failures WHERE source = 'backfill'")
    for f in open_rows:
        con.execute(
            "INSERT OR IGNORE INTO rescue_failures (metadata_id, site, status, reason, http_status, wanted, costar_only, task_id, "
            "first_failed_at, last_failed_at, retries, resolved_by, source) VALUES (?, ?, ?, ?, NULL, ?, ?, ?, ?, ?, 0, '', 'backfill')",
            (
                f.metadata_id,
                f.site,
                f.status,
                f.reason,
                json.dumps(["*"]),
                int(f.costar_only),
                f.task_id,
                f.when,
                f.when,
            ),
        )
    for site, h in health.items():
        con.execute(
            "INSERT OR IGNORE INTO rescue_site_health (site, consecutive_failures, last_failure_at, last_success_at, faulty_since, "
            "recovery_note) VALUES (?, ?, ?, ?, ?, ?)",
            (site, h.consecutive, h.last_failure, h.last_success, now if h.faulty else None, json.dumps(MARK)),
        )
    con.commit()
    print(f"已写入: 失败行 {len(open_rows)} 条, 站点健康 {len(health)} 站")  # noqa: T201
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
