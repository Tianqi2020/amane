"""G01a-13: 迁移 a5e18c3d7b92 回填 last_scraped_at 不应让存量演员看起来是「刚刮过」.

前提: 升级前刮过的演员, 站点快照取得于 90 天前; 缓存期 30 天 (清单 E-05 / B-31); 快照时间只在快照自己的 ``fetched_at`` 里.
两条分开看: (1) 缓存过期判断是否被回填值推迟; (2) 回填值本身是否是真实刮削时间 (它被「按规则重跑」当作「上次处理时间」用)."""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest.mock import MagicMock

import pytest
from alembic import command
from sqlalchemy import Connection, create_engine, text

from amane.db.models import Actor
from amane.handlers import ActorScrapeHandler
from amane.sources import runtime as sources_runtime
from tests.helpers import alembic_config

FETCHED = datetime.now(UTC) - timedelta(days=90)


def _upgraded_actor(tmp_path: Path) -> tuple[datetime, dict]:
    cfg = alembic_config(tmp_path / "migrate.db")
    command.upgrade(cfg, "c7a3e5b19d40")
    url = cfg.get_main_option("sqlalchemy.url")
    assert url is not None
    engine = create_engine(url)
    raw = {"minnano": {"name": "A", "fetched_at": FETCHED.isoformat()}}
    with engine.begin() as conn:
        columns = conn.execute(text("PRAGMA table_info(actors)")).all()
        row = {
            c[1]: (0 if any(t in c[2].upper() for t in ("INT", "FLOAT", "BOOL")) else "{}")
            for c in columns
            if c[3] and c[4] is None and not c[5]
        }
        row.update(name="A", raw=json.dumps(raw))
        conn.execute(text(f"INSERT INTO actors ({', '.join(row)}) VALUES ({', '.join(':' + n for n in row)})"), row)
    command.upgrade(cfg, "a5e18c3d7b92")
    with engine.connect() as conn:
        stamp = conn.execute(text("SELECT last_scraped_at FROM actors")).scalar_one()
    engine.dispose()
    return datetime.fromisoformat(str(stamp)).replace(tzinfo=UTC), raw


@pytest.mark.asyncio
async def test_backfilled_time_does_not_delay_cache_expiry(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    stamp, raw = _upgraded_actor(tmp_path)
    monkeypatch.setattr(sources_runtime, "get_store", lambda: None)
    actor = Actor(id=1, name="A", raw=raw, last_scraped_at=stamp)
    handler = ActorScrapeHandler.__new__(ActorScrapeHandler)
    handler._repo = MagicMock()
    assert await handler._expired_snapshot_sites(actor, 30) == {"minnano"}


def test_backfilled_time_is_the_real_scrape_time(tmp_path: Path) -> None:
    stamp, _ = _upgraded_actor(tmp_path)
    assert stamp <= FETCHED + timedelta(days=1), f"snapshot fetched {FETCHED:%F}, last_scraped_at = {stamp:%F}"
