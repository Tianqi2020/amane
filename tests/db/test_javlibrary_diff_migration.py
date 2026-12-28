"""差异审批的四张表: 迁移能从上一版升到 head, 也能降回去."""

from pathlib import Path

from alembic import command
from alembic.script import ScriptDirectory
from sqlalchemy import create_engine, inspect

from tests.helpers import alembic_config

_PREVIOUS = "b7c3a91f5d20"
_TARGET = "a4d1c7e9b260"
_TABLES = {"javlibrary_remote", "javlibrary_remote_state", "watch_marks", "javlibrary_decisions"}


def test_upgrade_and_downgrade(tmp_path: Path) -> None:
    db_path = tmp_path / "migrate.db"
    cfg = alembic_config(db_path)
    command.upgrade(cfg, _PREVIOUS)
    engine = create_engine(f"sqlite:///{db_path}")
    assert not _TABLES & set(inspect(engine).get_table_names())

    command.upgrade(cfg, "head")
    assert set(inspect(engine).get_table_names()) >= _TABLES
    assert len(ScriptDirectory.from_config(cfg).get_heads()) == 1

    command.downgrade(cfg, _PREVIOUS)
    assert not _TABLES & set(inspect(engine).get_table_names())
