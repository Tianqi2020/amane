"""Schedule.cron_local 迁移: 已有行保持 UTC 口径, 迁移链只有一个 head."""

from __future__ import annotations

from pathlib import Path

import pytest
from alembic import command
from alembic.config import Config
from alembic.script import ScriptDirectory
from sqlalchemy import create_engine, text

from tests.helpers import alembic_config


@pytest.fixture
def alembic_cfg(tmp_path: Path) -> Config:
    return alembic_config(tmp_path / "migrate.db")


def test_existing_schedule_rows_stay_utc(alembic_cfg: Config) -> None:
    previous, target = "4898f6ec5482", "f139729271a5"
    command.upgrade(alembic_cfg, previous)
    url = alembic_cfg.get_main_option("sqlalchemy.url")
    assert url is not None
    engine = create_engine(url)
    with engine.begin() as conn:
        conn.execute(
            text(
                "INSERT INTO schedules (name, cron, task_type, payload, enabled) "
                "VALUES ('old', '0 3 * * *', 'CLEANUP', '{}', 1)"
            )
        )

    command.upgrade(alembic_cfg, target)

    with engine.begin() as conn:
        assert conn.execute(text("SELECT cron, cron_local FROM schedules")).one() == ("0 3 * * *", 0)
        conn.execute(
            text("INSERT INTO schedules (cron, task_type, payload, enabled) VALUES ('0 1 * * *', 'CLEANUP', '{}', 1)")
        )
        assert conn.execute(text("SELECT cron_local FROM schedules WHERE cron = '0 1 * * *'")).scalar_one() == 0
    engine.dispose()


def test_single_alembic_head(alembic_cfg: Config) -> None:
    assert len(ScriptDirectory.from_config(alembic_cfg).get_heads()) == 1
