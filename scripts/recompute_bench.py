"""对比离线重算在本进程与多进程分片下的结果与耗时 (重算结果不落表). 用在数据目录的副本上, 不要指向在用的数据目录.

只认带标记文件 ``recompute-bench-copy`` 的目录: 拷好副本后自己在里面建一个空的同名文件 (应用从不建它, 所以在用的
数据目录, 不管由哪种启动方式指定、当时开没开着, 都过不了). 另外直接拒绝: 库正被应用开着; 是 (或在里面) 环境变量 ``AMANE_DATA_DIR``、桌面版默认数据目录、桌面版 ``desktop.env``
指定的目录.

    python scripts/recompute_bench.py --data-dir <副本目录> --limit 1500 --processes 1,4
    python scripts/recompute_bench.py --data-dir <副本目录> --limit 100000 --processes 6 --allow-model-calls --compare-run <运行编号>

逐个进程数把同一批影片算一遍: 记耗时、每秒部数、CPU 秒数 (本进程加子进程) 与平均用到几个核; 最后逐部比对各次结果行
(去掉运行编号; 明细按解包后的内容、逐字段比), 列出不一致的影片与各键不一致的部数. 1 表示在本进程里算 (与不开子进程的重算任务同一条路径).

``--allow-model-calls``: 与允许调模型的重算任务一样翻译与裁决 (会真的调本机模型与 CLI, 译文与裁决写进副本的缓存), 名额按副本设置
(``llm.max_concurrency`` / ``nfo_import.cli_max_concurrency``) 建跨进程共用的一份, 并每 0.2 秒记一次在用的模型名额, 报各在用数的时间占比.
先跑的进程数会把译文写进缓存, 后跑的大多命中缓存, 所以比耗时一次只给一个进程数.
``--compare-run``: 再与副本 ``lineage.db`` 里这次运行留下的结果行逐部比 (同一批影片).
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import sqlite3
import sys
import time
from collections import Counter
from contextlib import suppress
from pathlib import Path
from typing import Any

import psutil

from amane.app.recompute_worker import worker_main, worker_runtime
from amane.config import ConfigManager
from amane.db.script_writes import database_busy
from amane.handlers.models import RecomputePayload
from amane.handlers.recompute_pool import RecomputePool, WorkerJob
from amane.lineage import recompute as store_api
from amane.lineage.store import LINEAGE_DB_NAME
from amane.llm.shared_slots import SharedModelSlots
from amane.observability import setup_logging

SAMPLE_SECONDS = 0.2
COPY_MARKER = "recompute-bench-copy"


def _stable(row: dict[str, Any]) -> dict[str, Any]:
    out = {k: v for k, v in row.items() if k not in ("run_id", "detail") and not k.startswith("_")}
    out["detail"] = store_api.unpack_detail(row.get("detail"))
    return out


def _flat(row: dict[str, Any]) -> dict[str, Any]:
    """明细展开成逐字段的键 (``fields.<字段>``、``detail.<部分>``), 便于看出哪几个字段不一致."""
    out = {k: v for k, v in row.items() if k != "detail"}
    for part, value in (row.get("detail") or {}).items():
        if part == "fields" and isinstance(value, dict):
            out.update({f"fields.{name}": v for name, v in value.items()})
        else:
            out[f"detail.{part}"] = value
    return out


def _stored(data_dir: Path, run_id: str, ids: list[int], keys: set[str]) -> dict[int, Any]:
    """副本 ``lineage.db`` 里某次运行的结果行 (只取 ``keys`` 这些列), 只读打开."""
    wanted = set(ids)
    conn = sqlite3.connect(f"file:{data_dir / LINEAGE_DB_NAME}?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row
    try:
        rows = conn.execute(f"SELECT * FROM {store_api.RESULTS} WHERE run_id = ? ORDER BY id", (run_id,)).fetchall()
    finally:
        conn.close()
    out: dict[int, Any] = {}
    for row in rows:
        item = dict(row)
        if int(item["metadata_id"]) in wanted:
            out[int(item["metadata_id"])] = _stable({k: v for k, v in item.items() if k in keys})
    return out


def _compare(label: str, ids: list[int], a: dict[int, Any], b: dict[int, Any], show: int) -> None:
    diff = [i for i in ids if a.get(i) != b.get(i)]
    by_key: Counter[str] = Counter()
    for i in diff:
        fa, fb = _flat(a.get(i) or {}), _flat(b.get(i) or {})
        by_key.update(k for k in set(fa) | set(fb) if fa.get(k) != fb.get(k))
    print(f"compare {label}: movies={len(ids)} differ={len(diff)} keys={dict(by_key.most_common())}")  # noqa: T201
    for i in diff[:show]:
        fa, fb = _flat(a.get(i) or {}), _flat(b.get(i) or {})
        keys = sorted(k for k in set(fa) | set(fb) if fa.get(k) != fb.get(k))
        print(f"  id={i} keys={keys} a={ {k: fa.get(k) for k in keys} } b={ {k: fb.get(k) for k in keys} }")  # noqa: T201


async def _sample_slots(slots: SharedModelSlots, cap: int, seen: Counter[int]) -> None:
    """每隔一会儿记一次在用的模型名额 (信号量取不到当前值的平台上不记)."""
    with suppress(NotImplementedError):
        while True:
            seen[cap - slots.llm.get_value()] += 1
            await asyncio.sleep(SAMPLE_SECONDS)


def _cpu_seconds(proc: psutil.Process) -> float:
    t = proc.cpu_times()
    return t.user + t.system


async def _run(data_dir: Path, ids: list[int], processes: int, payload: RecomputePayload) -> tuple[dict[int, Any], str]:
    async with worker_runtime(data_dir) as runtime:
        hot = ConfigManager.with_cold().hot
        rating = hot.rating
        llm_cap = max(1, hot.llm.max_concurrency)
        slots = (
            SharedModelSlots.create(llm=llm_cap, cli=hot.nfo_import.cli_max_concurrency)
            if payload.allow_model_calls
            else None
        )
        seen: Counter[int] = Counter()
        sampler: asyncio.Task[None] | None = None
        me = psutil.Process()
        cpu0 = _cpu_seconds(me)
        began = time.monotonic()
        rows: list[dict[str, Any]] = []
        pool: RecomputePool | None = None
        workers: list[psutil.Process] = []
        try:
            if processes > 1:
                job = WorkerJob(str(data_dir), "bench", payload.model_dump_json(), rating.model_dump_json(), slots)
                pool = RecomputePool(worker_main, job, processes, piece=payload.concurrency * 2)
                await pool.start()
                workers = [psutil.Process(p.pid) for p in me.children() if p.pid != me.pid]
                began = time.monotonic()  # 只算计算本身, 不含子进程组装
                cpu0 = _cpu_seconds(me) + sum(_cpu_seconds(w) for w in workers)
            if slots is not None:
                sampler = asyncio.create_task(_sample_slots(slots, llm_cap, seen))
            # 与重算任务的本进程路径一样: 允许调模型时同时算的部数不超过模型名额
            gate = asyncio.Semaphore(min(payload.concurrency, llm_cap) if slots is not None else payload.concurrency)
            for batch_no, start in enumerate(range(0, len(ids), payload.batch)):
                chunk = ids[start : start + payload.batch]
                if pool is not None:
                    rows += await pool.rows(batch_no, chunk, _no_wait)
                else:
                    rules = await runtime.repo.load_facet_rules()
                    rows += await runtime.handler.compute(
                        chunk, payload, runtime.sources, rating, "bench", rules, gate=gate, slots=slots
                    )
                print(f"  p={processes} {len(rows)}/{len(ids)}", flush=True)  # noqa: T201
            wall = time.monotonic() - began
            cpu = _cpu_seconds(me) + sum(_cpu_seconds(w) for w in workers if w.is_running()) - cpu0
        finally:
            if sampler is not None:
                sampler.cancel()
                with suppress(asyncio.CancelledError):
                    await sampler
            if pool is not None:
                await pool.close()
    statuses: dict[str, int] = {}
    for r in rows:
        statuses[r["status"]] = statuses.get(r["status"], 0) + 1
    line = (
        f"processes={processes} movies={len(rows)} wall={wall:.1f}s movies/s={len(rows) / wall:.2f} "
        f"cpu={cpu:.1f}s cores~{cpu / wall:.2f} status={json.dumps(statuses, ensure_ascii=False)}"
    )
    if total := sum(seen.values()):
        share = {n: f"{seen[n] / total:.0%}" for n in sorted(seen)}
        line += f" model_slots_in_use={json.dumps(share)}"
    return {int(r["metadata_id"]): _stable(r) for r in rows}, line


async def _no_wait() -> None:
    return None


def desktop_data_dirs() -> list[Path]:
    """(fork, Q471) 桌面版 (正式版) 的默认数据目录, 以及它的 ``desktop.env`` 指定的数据目录."""
    if sys.platform == "win32":
        base = os.environ.get("LOCALAPPDATA")
        default = Path(base) / "Amane" if base else None
    else:
        default = Path.home() / "Library" / "Application Support" / "Amane"
    if default is None:
        return []
    dirs = [default]
    with suppress(OSError):
        for line in (default / "desktop.env").read_text(encoding="utf-8-sig").splitlines():
            key, sep, value = line.strip().partition("=")
            if sep and key.strip() == "AMANE_DATA_DIR" and (path := value.strip().strip("\"'")):
                dirs.append(Path(path))
    return dirs


def check_data_dir(data_dir: Path) -> None:
    """(fork, Q471) 本脚本只用在副本上: 指到在用的、配置给应用的数据目录时抛 ``SystemExit``."""
    target = data_dir.resolve()
    configured = os.environ.get("AMANE_DATA_DIR")
    for live in [*desktop_data_dirs(), *([Path(configured)] if configured else [])]:
        if target.is_relative_to(live.resolve()):
            raise SystemExit(f"错误: {target} 是应用配置的数据目录 ({live}); 复制一份副本再跑.")
    if not (target / COPY_MARKER).is_file():
        raise SystemExit(f"错误: {target} 里没有标记文件 {COPY_MARKER}; 确认它是副本后在里面建一个空文件再跑.")
    db = target / "amane.db"
    if not db.is_file():
        raise SystemExit(f"错误: {target} 里没有 amane.db.")
    if (reason := database_busy(db)) is not None:
        raise SystemExit(f"错误: {db} 正被别的程序开着 ({reason}); 复制一份副本再跑.")


async def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--data-dir", type=Path, required=True)
    parser.add_argument("--limit", type=int, default=1000)
    parser.add_argument("--offset", type=int, default=0)
    parser.add_argument("--processes", default="1,4")
    parser.add_argument("--concurrency", type=int, default=4)
    parser.add_argument("--show", type=int, default=10)
    parser.add_argument("--allow-model-calls", action="store_true")
    parser.add_argument("--compare-run", default=None, help="与副本里这次运行的结果行逐部比")
    args = parser.parse_args()
    setup_logging("WARNING")
    check_data_dir(args.data_dir)
    data_dir = args.data_dir.resolve()
    os.environ["AMANE_DATA_DIR"] = str(data_dir)  # 子进程继承, 组装时读同一个副本
    payload = RecomputePayload(concurrency=args.concurrency, allow_model_calls=args.allow_model_calls)
    async with worker_runtime(data_dir) as runtime:
        live = sorted(await runtime.repo.live_metadata_ids())
    ids = live[args.offset : args.offset + args.limit]
    print(f"data_dir={data_dir} live={len(live)} picked={len(ids)} cpu_count={os.cpu_count()}")  # noqa: T201
    results: dict[int, dict[int, Any]] = {}
    lines: list[str] = []
    for p in (int(x) for x in args.processes.split(",")):
        results[p], line = await _run(data_dir, ids, p, payload)
        lines.append(line)
        print(line, flush=True)  # noqa: T201
    base_p, *others = list(results)
    for p in others:
        _compare(f"p={base_p} vs p={p}", ids, results[base_p], results[p], args.show)
    if args.compare_run:
        keys = {k for rows in results.values() for row in rows.values() for k in row}
        stored = _stored(data_dir, args.compare_run, ids, keys)
        print(f"run {args.compare_run}: stored rows for picked movies={len(stored)}")  # noqa: T201
        for p, rows in results.items():
            _compare(f"run {args.compare_run} vs p={p}", ids, stored, rows, args.show)
    print("\n".join(lines))  # noqa: T201


if __name__ == "__main__":
    asyncio.run(main())
