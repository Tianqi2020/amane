"""合集识别三张表的迁移: 建表与往返."""

from pathlib import Path

from alembic import command
from sqlalchemy import create_engine, inspect

from tests.helpers import alembic_config

PREVIOUS, TARGET = "639ea17309dd", "4563d6d5f0be"
TABLES = {"movie_compilations", "compilation_links", "compilation_edits"}


def test_upgrade_creates_the_tables_and_downgrade_drops_them(tmp_path: Path) -> None:
    config = alembic_config(tmp_path / "migrate.db")
    url = config.get_main_option("sqlalchemy.url")
    assert url is not None
    engine = create_engine(url)
    for step, target, present in (
        (command.upgrade, PREVIOUS, set()),
        (command.upgrade, TARGET, TABLES),
        (command.downgrade, PREVIOUS, set()),
    ):
        step(config, target)
        with engine.connect() as conn:
            assert TABLES & set(inspect(conn).get_table_names()) == present
