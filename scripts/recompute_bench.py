"""对比离线重算在本进程与多进程分片下的结果与耗时 (只读, 不落表). 用在数据目录的副本上, 不要指向在用的数据目录.

    python scripts/recompute_bench.py --data-dir <副本目录> --limit 1500 --processes 1,4

逐个进程数把同一批影片算一遍: 记耗时、每秒部数、CPU 秒数 (本进程加子进程) 与平均用到几个核; 最后逐部比对各次结果行
(去掉运行编号; 明细按解包后的内容比), 列出不一致的影片. 1 表示在本进程里算 (与不开子进程的重算任务同一条路径).
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import time
from pathlib import Path
from typing import Any

import psutil

from amane.app.recompute_worker import worker_main, worker_runtime
from amane.config import ConfigManager
from amane.handlers.models import RecomputePayload
from amane.handlers.recompute_pool import RecomputePool, WorkerJob
from amane.lineage import recompute as store_api
from amane.observability import setup_logging


def _stable(row: dict[str, Any]) -> dict[str, Any]:
    out = {k: v for k, v in row.items() if k not in ("run_id", "detail") and not k.startswith("_")}
    out["detail"] = store_api.unpack_detail(row.get("detail"))
    return out


def _cpu_seconds(proc: psutil.Process) -> float:
    t = proc.cpu_times()
    return t.user + t.system


async def _run(data_dir: Path, ids: list[int], processes: int, payload: RecomputePayload) -> tuple[dict[int, Any], str]:
    async with worker_runtime(data_dir) as runtime:
        rating = ConfigManager.with_cold().hot.rating
        me = psutil.Process()
        cpu0 = _cpu_seconds(me)
        began = time.monotonic()
        rows: list[dict[str, Any]] = []
        pool: RecomputePool | None = None
        workers: list[psutil.Process] = []
        try:
            if processes > 1:
                job = WorkerJob(str(data_dir), "bench", payload.model_dump_json(), rating.model_dump_json())
                pool = RecomputePool(worker_main, job, processes, piece=payload.concurrency * 2)
                await pool.start()
                workers = [psutil.Process(p.pid) for p in me.children() if p.pid != me.pid]
                began = time.monotonic()  # 只算计算本身, 不含子进程组装
                cpu0 = _cpu_seconds(me) + sum(_cpu_seconds(w) for w in workers)
            gate = asyncio.Semaphore(payload.concurrency)
            for batch_no, start in enumerate(range(0, len(ids), payload.batch)):
                chunk = ids[start : start + payload.batch]
                if pool is not None:
                    rows += await pool.rows(batch_no, chunk, _no_wait)
                else:
                    rules = await runtime.repo.load_facet_rules()
                    rows += await runtime.handler.compute(
                        chunk, payload, runtime.sources, rating, "bench", rules, gate=gate
                    )
                print(f"  p={processes} {len(rows)}/{len(ids)}", flush=True)  # noqa: T201
            wall = time.monotonic() - began
            cpu = _cpu_seconds(me) + sum(_cpu_seconds(w) for w in workers if w.is_running()) - cpu0
        finally:
            if pool is not None:
                await pool.close()
    statuses: dict[str, int] = {}
    for r in rows:
        statuses[r["status"]] = statuses.get(r["status"], 0) + 1
    line = (
        f"processes={processes} movies={len(rows)} wall={wall:.1f}s movies/s={len(rows) / wall:.2f} "
        f"cpu={cpu:.1f}s cores~{cpu / wall:.2f} status={json.dumps(statuses, ensure_ascii=False)}"
    )
    return {int(r["metadata_id"]): _stable(r) for r in rows}, line


async def _no_wait() -> None:
    return None


async def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--data-dir", type=Path, required=True)
    parser.add_argument("--limit", type=int, default=1000)
    parser.add_argument("--offset", type=int, default=0)
    parser.add_argument("--processes", default="1,4")
    parser.add_argument("--concurrency", type=int, default=4)
    parser.add_argument("--show", type=int, default=10)
    args = parser.parse_args()
    setup_logging("WARNING")
    data_dir = args.data_dir.resolve()
    os.environ["AMANE_DATA_DIR"] = str(data_dir)  # 子进程继承, 组装时读同一个副本
    payload = RecomputePayload(concurrency=args.concurrency)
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
        diff = [i for i in ids if results[base_p].get(i) != results[p].get(i)]
        print(f"compare p={base_p} vs p={p}: movies={len(ids)} differ={len(diff)}")  # noqa: T201
        for i in diff[: args.show]:
            a, b = results[base_p].get(i) or {}, results[p].get(i) or {}
            keys = sorted(k for k in set(a) | set(b) if a.get(k) != b.get(k))
            print(f"  id={i} keys={keys} a={ {k: a.get(k) for k in keys} } b={ {k: b.get(k) for k in keys} }")  # noqa: T201
    print("\n".join(lines))  # noqa: T201


if __name__ == "__main__":
    asyncio.run(main())
