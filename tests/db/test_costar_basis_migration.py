"""共演记录加依据列的迁移: 只加一列, 旧行原样; 能降回去."""

from pathlib import Path

from alembic import command
from sqlalchemy import create_engine, inspect

from tests.helpers import alembic_config

_BEFORE, _AFTER = "c41a7d9e2b58", "a5e0c7b93d14"


def test_upgrade_adds_the_column_and_downgrade_removes_it(tmp_path: Path) -> None:
    config = alembic_config(tmp_path / "migrate.db")
    url = config.get_main_option("sqlalchemy.url")
    assert url is not None
    command.upgrade(config, _BEFORE)
    engine = create_engine(url)
    before = {column["name"] for column in inspect(engine).get_columns("costar_records")}

    command.upgrade(config, _AFTER)
    assert {column["name"] for column in inspect(engine).get_columns("costar_records")} == {*before, "basis"}

    command.downgrade(config, _BEFORE)
    assert {column["name"] for column in inspect(engine).get_columns("costar_records")} == before
    engine.dispose()
