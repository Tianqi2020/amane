"""rescue_failures 存量回填 (迁移里的数据步骤) 的口径: 没有失败原因的当查无此片、站点恢复后算解决、未解决且影片仍在库才回填; 降级可撤销."""

from __future__ import annotations

import importlib
import json

import pytest
import sqlalchemy as sa
from alembic.migration import MigrationContext
from alembic.operations import Operations

from amane.db.rescue_failure_models import RescueFailure, RescueSiteHealth

migration = importlib.import_module("amane.db.migrations.versions.7c3e91d2a5b8_rescue_failures_backfill")


def _report(*entries: dict[str, object]) -> str:
    return json.dumps({"metadata_id": 1, "rescue_report": list(entries)})


@pytest.fixture
def conn():
    engine = sa.create_engine("sqlite://")
    with engine.begin() as c:
        c.execute(sa.text("CREATE TABLE metadata (id INTEGER PRIMARY KEY)"))
        c.execute(
            sa.text(
                "CREATE TABLE tasks (id INTEGER PRIMARY KEY, type TEXT, status TEXT, created_at TEXT, finished_at TEXT, "
                "result JSON)"
            )
        )
        RescueFailure.__table__.create(c)  # type: ignore[attr-defined]
        RescueSiteHealth.__table__.create(c)  # type: ignore[attr-defined]
        c.execute(sa.text("INSERT INTO metadata (id) VALUES (1), (2)"))
        yield c
    engine.dispose()


def _task(c: sa.Connection, task_id: int, result: str) -> None:
    c.execute(
        sa.text("INSERT INTO tasks VALUES (:i, 'SCRAPE', 'DONE', '2026-11-30 00:00:00', '2026-12-01 00:00:00', :r)"),
        {"i": task_id, "r": result},
    )


def _run(c: sa.Connection, fn: str) -> None:
    with Operations.context(MigrationContext.configure(c)):
        getattr(migration, fn)()


def test_backfill_keeps_real_failures_drops_misses_and_is_revertable(conn: sa.Connection) -> None:
    for i in range(1, 5):  # hmv: 连续 4 次没有原因的失败 = 200 空 / None, 不算故障
        _task(conn, i, _report({"site": "hmv", "status": "failed"}))
    _task(conn, 5, _report({"site": "surugaya", "status": "failed", "reason": "cloudflare_challenge"}))
    _task(conn, 6, _report({"site": "javlibrary", "status": "timeout", "reason": "queue_timeout"}))
    _task(conn, 7, _report({"site": "wayback_dmm", "status": "failed", "reason": "rate_limited"}))
    _task(conn, 8, _report({"site": "wayback_dmm", "status": "skipped", "reason": "nothing_to_fill"}))  # 字段齐了: 解决
    _run(conn, "upgrade")

    rows = conn.execute(sa.text("SELECT site, reason, source FROM rescue_failures ORDER BY site")).all()
    assert [tuple(r) for r in rows] == [
        ("javlibrary", "queue_timeout", "backfill"),
        ("surugaya", "cloudflare_challenge", "backfill"),
    ]
    health = {
        r[0]: (r[1], r[2])
        for r in conn.execute(sa.text("SELECT site, consecutive_failures, faulty_since FROM rescue_site_health"))
    }
    assert health["hmv"] == (0, None)  # 没有原因的不计失败, 更不会判故障
    assert health["javlibrary"] == (0, None)  # 排队超时没发请求, 不计入站点健康
    assert health["surugaya"][0] == 1

    _run(conn, "downgrade")
    assert conn.execute(sa.text("SELECT count(*) FROM rescue_failures")).scalar() == 0
    assert conn.execute(sa.text("SELECT count(*) FROM rescue_site_health")).scalar() == 0


def test_backfill_uses_the_creation_time_when_finished_at_is_missing(conn: sa.Connection) -> None:
    """(fork, Q453) ``finished_at`` 为空的任务行: 时间取 ``created_at``, 不写成字符串 "None"."""
    _task(conn, 1, _report({"site": "javdatabase", "status": "failed", "reason": "timeout"}))
    conn.execute(sa.text("UPDATE tasks SET finished_at = NULL"))
    _run(conn, "upgrade")
    failures = conn.execute(sa.text("SELECT first_failed_at, last_failed_at FROM rescue_failures")).all()
    health = conn.execute(sa.text("SELECT last_failure_at FROM rescue_site_health")).all()
    assert [tuple(r) for r in failures] == [("2026-11-30 00:00:00", "2026-11-30 00:00:00")]
    assert [tuple(r) for r in health] == [("2026-11-30 00:00:00",)]
