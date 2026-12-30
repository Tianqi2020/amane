"""G01a-04: 数据迁移不应把 metadata 整表 (连 raw JSON) 一次读进内存.

前提: 从这两个迁移之前的版本升级、片库里每部片带几十到上百 KB 的各站原始快照 (用临时 sqlite 库, 300 部、每部约 100KB).
测的是上游两个迁移 (e23ae9ca4a36、c4f17334c3ea); 存量行已是新格式, 不需改写, 峰值只来自读取."""

from __future__ import annotations

import json
import tracemalloc
from pathlib import Path

import pytest
from alembic import command
from sqlalchemy import create_engine, text

from tests.helpers import alembic_config

_ROWS = 300
_RAW_BYTES = 100_000


def _fill(url: str) -> None:
    engine = create_engine(url)
    raw = json.dumps({"javdb": {"score_max": 5.0, "plot": "x" * _RAW_BYTES}})
    with engine.begin() as conn:
        columns = conn.execute(text("PRAGMA table_info(metadata)")).all()
        needed = {
            c[1]: (0 if any(t in c[2].upper() for t in ("INT", "FLOAT", "BOOL")) else "{}")
            for c in columns
            if c[3] and c[4] is None and not c[5]
        }
        names = list(dict.fromkeys([*needed, "number", "raw", "scores"]))
        stmt = text(f"INSERT INTO metadata ({', '.join(names)}) VALUES ({', '.join(':' + n for n in names)})")
        for i in range(_ROWS):
            conn.execute(stmt, {**needed, "number": f"AAA-{i:03}", "raw": raw, "scores": "{}"})
    engine.dispose()


@pytest.mark.parametrize(
    ("previous", "target"),
    [("140a67ab3526", "e23ae9ca4a36"), ("6d6ec00ff658", "c4f17334c3ea")],
)
def test_migration_reads_metadata_in_batches(tmp_path: Path, previous: str, target: str) -> None:
    cfg = alembic_config(tmp_path / "migrate.db")
    command.upgrade(cfg, previous)
    url = cfg.get_main_option("sqlalchemy.url")
    assert url is not None
    _fill(url)
    tracemalloc.start()
    try:
        command.upgrade(cfg, target)
        peak = tracemalloc.get_traced_memory()[1]
    finally:
        tracemalloc.stop()
    total = _ROWS * _RAW_BYTES
    assert peak < total / 2, f"peak {peak / 1e6:.0f} MB for {total / 1e6:.0f} MB of raw"
