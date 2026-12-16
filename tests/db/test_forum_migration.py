"""迁移: 论坛下载的三张表 (forum_resources / forum_links / forum_tracking) 与唯一约束, 降级干净."""

from __future__ import annotations

from typing import TYPE_CHECKING

import pytest
from alembic import command
from alembic.script import ScriptDirectory
from sqlalchemy import create_engine, inspect, text
from sqlalchemy.exc import IntegrityError

from tests.helpers import alembic_config

if TYPE_CHECKING:
    from pathlib import Path

    from alembic.config import Config

_PREVIOUS = "e51ce5a981f8"
_TARGET = "63ffca581517"
_TABLES = {"forum_resources", "forum_links", "forum_tracking"}


@pytest.fixture
def alembic_cfg(tmp_path: Path) -> Config:
    return alembic_config(tmp_path / "migrate.db")


def test_single_head_after_forum_migration(alembic_cfg: Config) -> None:
    heads = ScriptDirectory.from_config(alembic_cfg).get_heads()
    assert len(heads) == 1


def test_upgrade_creates_tables_and_unique_link_key_then_downgrade_drops_them(alembic_cfg: Config) -> None:
    command.upgrade(alembic_cfg, _PREVIOUS)
    url = alembic_cfg.get_main_option("sqlalchemy.url")
    assert url is not None
    engine = create_engine(url)
    with engine.connect() as conn:
        assert not _TABLES & set(inspect(conn).get_table_names())

    command.upgrade(alembic_cfg, _TARGET)
    insert = text(
        "INSERT INTO forum_links (number, resource_id, source, value, created_at) "
        "VALUES ('SSIS-961', 'r1', 'magnet', 'magnet:?xt=urn:btih:x', CURRENT_TIMESTAMP)"
    )
    with engine.begin() as conn:
        assert set(inspect(conn).get_table_names()) >= _TABLES
        conn.execute(insert)
    with pytest.raises(IntegrityError), engine.begin() as conn:
        conn.execute(insert)  # 同一帖同来源同值不重复

    command.downgrade(alembic_cfg, _PREVIOUS)
    with engine.connect() as conn:
        assert not _TABLES & set(inspect(conn).get_table_names())
    engine.dispose()
