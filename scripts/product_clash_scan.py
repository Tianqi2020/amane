# ruff: noqa: T201
"""只读: 数出库里按「同号撞片」规则会被判为旧 NFO 与网上是不同商品的片 (``aggregate.product_pick``).

用法: ``uv run python scripts/product_clash_scan.py <数据目录> [--limit N]`` (数据目录里要有 amane.db; 以 ``mode=ro`` 打开, 不写任何东西).
对每部有旧 NFO 快照与文件的片, 用库里现有的站点快照 + 文件时长 + 目录名重判一次, 打印判为「文件指向旧 NFO 那部 (库里错)」或
「文件指向网上那部 (旧 NFO 错)」的片. 阈值取默认值 (``PickSettings``).
"""

from __future__ import annotations

import argparse
import io
import json
import sqlite3
import sys
from pathlib import Path
from typing import cast

from amane.aggregate.identity import FileWitness, WitnessDecision, build_views, judge_sites, witness_view
from amane.aggregate.product_pick import ProductClues, folder_names
from amane.crawlers.models import FileDuration, MediaMetadata


def _meta(snap: dict) -> MediaMetadata | None:
    try:
        return MediaMetadata.model_validate({k: v for k, v in snap.items() if not k.startswith("_")})
    except ValueError:
        return None


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("data_dir")
    parser.add_argument("--limit", type=int, default=0)
    parser.add_argument("--verbose", action="store_true")
    args = parser.parse_args()
    cast("io.TextIOWrapper", sys.stdout).reconfigure(encoding="utf-8")
    db = sqlite3.connect(f"file:{Path(args.data_dir).as_posix()}/amane.db?mode=ro", uri=True)
    db.row_factory = sqlite3.Row
    rows = db.execute("select id, number, variant, raw from metadata where discarded_at is null order by id").fetchall()
    nfo_side: list[str] = []
    site_side: list[str] = []
    total = 0
    notes: dict[str, str] = {}
    for row in rows:
        raw = json.loads(row["raw"] or "{}")
        sources = {k: v for k, v in raw.items() if isinstance(v, dict) and not v.get("_stale")}
        nfo = _meta(sources["local_nfo"]) if isinstance(sources.get("local_nfo"), dict) else None
        file = db.execute(
            "select path, duration from media_files where metadata_id=? and duration is not null order by id limit 1",
            (row["id"],),
        ).fetchone()
        if nfo is None or file is None:
            continue
        total += 1
        items = [(k, m) for k, v in sources.items() if k != "local_nfo" and isinstance(v, dict) and (m := _meta(v))]
        views = build_views(items)
        view = witness_view(nfo)
        if not views or view is None:
            continue
        clues = ProductClues(folders=folder_names(file["path"], row["number"]), nfo_cid=nfo.source_url)
        witness = FileWitness(view=view, file_duration=FileDuration(file["duration"], 10.0, 5.0), nfo=nfo, clues=clues)
        report = judge_sites(views, views[0].site, witness).witness
        if report is None:
            continue
        label = f"{row['number']}" + (f"[{row['variant']}]" if row["variant"] else "")
        if report.decision is WitnessDecision.FILE and "文件指向旧 NFO" in report.note:
            nfo_side.append(label)
            notes[label] = report.note
        elif report.nfo_foreign:
            site_side.append(label)
            notes[label] = report.note
        if args.limit and total >= args.limit:
            break
    print(f"检查 {total} 部 (有旧 NFO 快照与文件时长)")
    print(f"文件指向旧 NFO 那部 (库里的商品可能错), {len(nfo_side)} 部: {' '.join(nfo_side)}")
    print(f"文件指向网上那部 (旧 NFO 描述的是另一部, 不取它的值), {len(site_side)} 部: {' '.join(site_side)}")
    if args.verbose:
        for label, note in notes.items():
            print(f"  {label}: {note}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
