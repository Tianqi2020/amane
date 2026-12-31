"""(fork, Q453) 迁移 ``a5e18c3d7b92`` 回填 ``actors.last_scraped_at``: 取快照 / 任务记下的真实时间, 不是升级时刻."""

from __future__ import annotations

import json
from typing import TYPE_CHECKING

from alembic import command
from sqlalchemy import Connection, create_engine, text

from tests.helpers import alembic_config

if TYPE_CHECKING:
    from pathlib import Path


def _insert(conn: Connection, table: str, **values: object) -> None:
    columns = conn.execute(text(f"PRAGMA table_info({table})")).all()
    row: dict[str, object] = {
        c[1]: (0 if any(t in c[2].upper() for t in ("INT", "FLOAT", "BOOL")) else "{}")
        for c in columns
        if c[3] and c[4] is None and not c[5]
    }
    row.update(values)
    conn.execute(text(f"INSERT INTO {table} ({', '.join(row)}) VALUES ({', '.join(':' + n for n in row)})"), row)


def test_backfill_uses_the_real_scrape_time(tmp_path: Path) -> None:
    cfg = alembic_config(tmp_path / "migrate.db")
    command.upgrade(cfg, "c7a3e5b19d40")
    url = cfg.get_main_option("sqlalchemy.url")
    assert url is not None
    engine = create_engine(url)
    snapshots = {
        "minnano": {"fetched_at": "2026-09-01T08:00:00+08:00"},
        "wikipedia": {"fetched_at": "2026-10-01T00:00:00+00:00"},
        "sougouwiki": {"fetched_at": "2026-11-01T00:00:00+00:00"},  # 不算演员刮削
    }
    with engine.begin() as conn:
        _insert(conn, "actors", id=1, name="A", raw=json.dumps(snapshots))
        _insert(conn, "actors", id=2, name="B", raw=json.dumps({"minnano": {"name": "B"}}))  # 快照没记时间
        _insert(conn, "actors", id=3, name="C", raw="{}")  # 只有任务记录
        _insert(conn, "actors", id=4, name="D", raw="{}")  # 没刮过
        for task_id, actor_id, finished in ((1, 1, "2026-12-01 00:00:00"), (2, 3, "2026-08-02 03:04:05")):
            _insert(
                conn,
                "tasks",
                id=task_id,
                type="ACTOR_SCRAPE",
                status="DONE",
                payload=json.dumps({"actor_id": actor_id}),
                finished_at=finished,
            )
    command.upgrade(cfg, "a5e18c3d7b92")
    with engine.connect() as conn:
        stamps = dict(conn.execute(text("SELECT id, last_scraped_at FROM actors")).tuples().all())
    engine.dispose()
    assert stamps[1] == "2026-10-01 00:00:00.000"
    assert stamps[2] is not None  # 什么时间都没记: 仍记升级时刻
    assert stamps[3] == "2026-08-02 03:04:05.000"
    assert stamps[4] is None
