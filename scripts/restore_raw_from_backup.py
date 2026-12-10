"""把备份库里「现库已没有」的站点原始快照放回 ``metadata.raw`` (数据三层: 外部原始数据不因重刮失败而丢).

按片、按站比对备份库与现库: 备份里有某站快照 (含带语言的节点 ``site:lang``)、现库该片完全没有这个站, 就是候选.
再看现库里这部片最近一次 SCRAPE 任务的结果给候选分类:

- ``excluded``: 该站在最近一次刮削的 ``excluded_sources`` 里 (身份核对认定不是这部片, 删快照是有意的), **默认不恢复**,
  ``--include-excluded`` 才恢复;
- ``failed``: 该站在 ``failed_sites`` 里 (登录墙 / 限流 / 超时 / 被拦截 / 查无此片), 恢复;
- ``not_queried``: 最近一次刮削没有该站 (没查, 或旧版本整体替换 raw 时顺带丢的, 如旧 NFO 快照 ``local_nfo``), 恢复;
- ``no_task``: 现库没有这部片的刮削记录, 恢复.

恢复的快照原样放回, 另加内部键 ``_restored_from`` (``backup`` 备份文件名、``backup_at`` 备份时间、``restored_at``);
``MediaMetadata`` 反序列化会忽略它. 已存在的站点从不覆盖. 写入走项目 repository (``update_metadata``: 写锁、重算综合评分).

默认只空跑: 只读打开两个库, 打印清单并在 ``--out-dir`` 写 CSV. ``--apply`` 才写库 (先停掉写库的任务并备份; 目标库须已迁移到最新版本).

用法::

    uv run python scripts/restore_raw_from_backup.py --db <amane.db> --backup <备份.bak> --out-dir <目录>
    uv run python scripts/restore_raw_from_backup.py --db <amane.db> --backup <备份.bak> --out-dir <目录> --apply [--sites javdb,dmm] [--include-excluded]
"""

import argparse
import asyncio
import csv
import json
import re
import sqlite3
import sys
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from amane.db import Repository
from amane.db.engine import create_async_engine_from_path
from amane.db.sqlite_migrate import needs_upgrade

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


def _last_scrapes(con: sqlite3.Connection) -> dict[int, tuple[int, dict[str, Any]]]:
    """metadata_id -> (任务号, 结果); 取每片 id 最大的 (最近的) SCRAPE 任务."""
    out: dict[int, tuple[int, dict[str, Any]]] = {}
    for tid, result in con.execute(
        "SELECT id, result FROM tasks WHERE type = 'SCRAPE' AND result IS NOT NULL ORDER BY id"
    ):
        try:
            data = json.loads(result)
        except ValueError:
            continue
        mid = data.get("metadata_id") if isinstance(data, dict) else None
        if isinstance(mid, int):
            out[mid] = (tid, data)
    return out


def find_candidates(
    db: Path, backup: Path, *, sites: set[str] | None = None
) -> tuple[list[Candidate], dict[int, dict[str, Any]]]:
    """返回候选清单与「备份里各片的 raw」(供写入时取快照)."""
    with (
        sqlite3.connect(f"file:{db.as_posix()}?mode=ro", uri=True) as cur,
        sqlite3.connect(f"file:{backup.as_posix()}?mode=ro", uri=True) as bak,
    ):
        now_raw, bak_raw = _load_raw(cur), _load_raw(bak)
        scrapes = _last_scrapes(cur)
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
            task = scrapes.get(mid)
            if task is None:
                out.append(Candidate(mid, number, site, tuple(nodes), "no_task", None, ""))
                continue
            tid, result = task
            excluded = {
                _site(str(e.get("site", ""))): str(e.get("reason", "")) for e in result.get("excluded_sources", [])
            }
            failed = {_site(str(s)) for s in result.get("failed_sites", [])}
            reasons = {
                _site(str(o.get("site"))): str(o.get("reason") or "")
                for o in result.get("outcomes", [])
                if o.get("outcome") == "failed"
            }
            if site in excluded:
                out.append(Candidate(mid, number, site, tuple(nodes), "excluded", tid, excluded[site]))
            elif site in failed:
                out.append(Candidate(mid, number, site, tuple(nodes), "failed", tid, reasons.get(site, "")))
            else:
                out.append(Candidate(mid, number, site, tuple(nodes), "not_queried", tid, ""))
    return out, {mid: raw for mid, (_, raw) in bak_raw.items()}


def write_csv(path: Path, rows: list[Candidate]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8-sig", newline="") as fh:
        writer = csv.writer(fh)
        writer.writerow(_CSV_HEADER)
        for c in rows:
            writer.writerow([c.metadata_id, c.number, c.site, "|".join(c.nodes), c.kind, c.task_id or "", c.reason])


def selected(candidates: list[Candidate], *, include_excluded: bool) -> list[Candidate]:
    return [c for c in candidates if include_excluded or c.kind != "excluded"]


async def apply_restore(
    db: Path, backup: Path, picks: list[Candidate], bak_raw: dict[int, dict[str, Any]]
) -> tuple[int, list[str]]:
    """经 repository 逐片写回; 写入时以现库当前 raw 为准, 已有的站不覆盖. 返回 (放回的站数, 跳过说明)."""
    try:
        stale = needs_upgrade(db)
    except RuntimeError as exc:
        raise SystemExit(f"错误: {exc}") from exc
    if stale:
        raise SystemExit("错误: 数据库没有迁移到最新版本; 先启动新版应用迁移, 本脚本不替用户迁移.")
    mark = {"backup": backup.name, "backup_at": backup_time(backup), "restored_at": datetime.now(UTC).isoformat()}
    by_meta: dict[int, list[Candidate]] = {}
    for c in picks:
        by_meta.setdefault(c.metadata_id, []).append(c)
    engine = await create_async_engine_from_path(db)
    done = 0
    skipped: list[str] = []
    try:
        repo = Repository(engine)
        for mid, items in by_meta.items():
            meta = await repo.get_metadata(mid)
            if meta is None:
                skipped.append(f"{mid}: 现库没有这部片")
                continue
            raw = dict(meta.raw or {})
            added = 0
            for c in items:
                if any(_site(k) == c.site for k in raw):
                    skipped.append(f"{mid} {c.number} {c.site}: 现库已有, 不覆盖")
                    continue
                for key in c.nodes:
                    snap = bak_raw[mid][key]
                    raw[key] = {**snap, RESTORED_MARK: mark} if isinstance(snap, dict) else snap
                added += 1
            if added:
                await repo.update_metadata(mid, raw=raw)
                done += added
    finally:
        await engine.dispose()
    return done, skipped


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--db", type=Path, required=True, help="现库 amane.db 路径")
    parser.add_argument("--backup", type=Path, required=True, help="备份库路径 (只读打开)")
    parser.add_argument("--out-dir", type=Path, required=True, help="CSV 输出目录")
    parser.add_argument("--sites", help="只处理这些站 (逗号分隔)")
    parser.add_argument("--include-excluded", action="store_true", help="连身份核对排除的站一并恢复 (默认不恢复)")
    parser.add_argument("--apply", action="store_true", help="真的写库 (默认只空跑)")
    args = parser.parse_args(argv)
    sites = {s.strip() for s in args.sites.split(",") if s.strip()} if args.sites else None
    candidates, bak_raw = find_candidates(args.db, args.backup, sites=sites)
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
    picks = selected(candidates, include_excluded=args.include_excluded)
    if not args.apply:
        print(f"空跑; 加 --apply 才写库 (将恢复 {len(picks)} 站次)")  # noqa: T201
        return 0
    done, skipped = asyncio.run(apply_restore(args.db, args.backup, picks, bak_raw))
    print(f"已放回 {done} 站次, 跳过 {len(skipped)}")  # noqa: T201
    for line in skipped:
        print(f"  跳过: {line}")  # noqa: T201
    return 0


if __name__ == "__main__":
    sys.exit(main())
