"""G01a-07: 回填迁移遇到 finished_at 为空的刮削任务行, 不应把时间写成字符串 "None".

前提 (现实中能否出现没有证实): 一条 DONE 的 SCRAPE 任务带 rescue_report 而 finished_at 是 NULL. 现行代码把任务置 DONE 时都同时写
finished_at (``db/repos/tasks.py``), 只有旧数据 / 外部改过的行才会这样; 列本身可空 (初始建表)."""

from __future__ import annotations

import json
from pathlib import Path

from alembic import command
from sqlalchemy import Connection, create_engine, text

from tests.helpers import alembic_config


def _insert(conn: Connection, table: str, **values: object) -> None:
    columns = conn.execute(text(f"PRAGMA table_info({table})")).all()
    row = {
        c[1]: (0 if any(t in c[2].upper() for t in ("INT", "FLOAT", "BOOL")) else "{}")
        for c in columns
        if c[3] and c[4] is None and not c[5]
    }
    row.update(values)
    conn.execute(text(f"INSERT INTO {table} ({', '.join(row)}) VALUES ({', '.join(':' + n for n in row)})"), row)


def test_backfill_never_writes_the_string_none_as_a_time(tmp_path: Path) -> None:
    cfg = alembic_config(tmp_path / "migrate.db")
    command.upgrade(cfg, "204d26ba9547")
    url = cfg.get_main_option("sqlalchemy.url")
    assert url is not None
    engine = create_engine(url)
    report = {"metadata_id": 1, "rescue_report": [{"site": "javdatabase", "status": "failed", "reason": "timeout"}]}
    with engine.begin() as conn:
        _insert(conn, "metadata", id=1, number="AAA-001")
        _insert(conn, "tasks", id=1, type="SCRAPE", status="DONE", result=json.dumps(report), finished_at=None)
    command.upgrade(cfg, "7c3e91d2a5b8")
    with engine.connect() as conn:
        failures = conn.execute(text("SELECT first_failed_at, last_failed_at FROM rescue_failures")).all()
        health = conn.execute(text("SELECT last_failure_at FROM rescue_site_health")).all()
    engine.dispose()
    assert "None" not in [v for row in [*failures, *health] for v in row], (failures, health)
