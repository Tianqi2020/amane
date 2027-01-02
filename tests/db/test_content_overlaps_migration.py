"""内容标记两张表与清单作品 ``llm_answer`` 列的迁移: 建表加列与往返."""

from pathlib import Path

from alembic import command
from sqlalchemy import create_engine, inspect

from tests.helpers import alembic_config

PREVIOUS, TARGET = "c623b4d8a1f7", "9a3f6c1d2b84"
TABLES = {"content_overlaps", "movie_forms"}


def test_upgrade_creates_tables_and_downgrade_drops_them(tmp_path: Path) -> None:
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
            columns = {c["name"] for c in inspect(conn).get_columns("series_catalog_works")}
            assert ("llm_answer" in columns) is bool(present)
    engine.dispose()
