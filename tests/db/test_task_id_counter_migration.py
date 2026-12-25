"""迁移: task_id_counter 起点取各任务号列与 tasks.id 的最大值; 回退只删这张表."""

from __future__ import annotations

from pathlib import Path

from alembic import command
from sqlalchemy import create_engine, inspect, text

from tests.helpers import alembic_config

_PREVIOUS = "196dbbb7c0b7"
_TARGET = "b7f41c9a2e60"


def test_floor_is_the_largest_id_seen_anywhere_and_downgrade_drops_it(tmp_path: Path) -> None:
    cfg = alembic_config(tmp_path / "migrate.db")
    command.upgrade(cfg, _PREVIOUS)
    url = cfg.get_main_option("sqlalchemy.url")
    assert url is not None
    engine = create_engine(url)
    with engine.begin() as conn:
        conn.execute(
            text(
                "INSERT INTO facet_film_rules (kind, metadata_id, source_name, target_name, previous_task_id, created_at) "
                "VALUES ('PUBLISHER', 1, 'a', 'A', 4321, CURRENT_TIMESTAMP)"
            )
        )

    command.upgrade(cfg, _TARGET)
    with engine.connect() as conn:
        assert conn.execute(text("SELECT last, side_scanned FROM task_id_counter")).all() == [(4321, 0)]

    command.downgrade(cfg, _PREVIOUS)
    with engine.connect() as conn:
        assert "task_id_counter" not in inspect(conn).get_table_names()
        assert conn.execute(text("SELECT previous_task_id FROM facet_film_rules")).scalar() == 4321
    engine.dispose()
