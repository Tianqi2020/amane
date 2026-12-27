"""记操作者的迁移: 只加列加表, 旧行原样; 能降回去."""

from pathlib import Path

from alembic import command
from sqlalchemy import create_engine, inspect, text

from tests.helpers import alembic_config

_BEFORE, _AFTER = "277e6c1b5c9d", "c41a7d9e2b58"


def test_upgrade_keeps_old_rows_and_downgrade_removes_the_additions(tmp_path: Path) -> None:
    config = alembic_config(tmp_path / "migrate.db")
    url = config.get_main_option("sqlalchemy.url")
    assert url is not None
    command.upgrade(config, _BEFORE)
    engine = create_engine(url)
    with engine.begin() as conn:
        conn.execute(
            text(
                "INSERT INTO processing_holds (number, key, reason, created_at)"
                " VALUES ('AAA-001', 'AAA001', 'other', '2026-01-01 00:00:00')"
            )
        )
        before = conn.execute(text("SELECT * FROM processing_holds")).mappings().one()

    command.upgrade(config, _AFTER)
    with engine.connect() as conn:
        after = conn.execute(text("SELECT * FROM processing_holds")).mappings().one()
    assert dict(after) == {**before, "operator": None, "release_operator": None}
    assert "operation_log" in inspect(engine).get_table_names()

    command.downgrade(config, _BEFORE)
    with engine.connect() as conn:
        assert dict(conn.execute(text("SELECT * FROM processing_holds")).mappings().one()) == dict(before)
    assert "operation_log" not in inspect(engine).get_table_names()
    engine.dispose()
