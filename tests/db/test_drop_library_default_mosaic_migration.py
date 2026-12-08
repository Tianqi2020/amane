"""迁移: 删除 libraries.default_mosaic 列. 重复影片的版本改按 NFO 判断, 不再有本库版本."""

from pathlib import Path

import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy import Connection, create_engine, text

from tests.helpers import alembic_config

_PREVIOUS = "7c2e9b4d1a35"
_TARGET = "b3d81f6a2e47"


@pytest.fixture
def alembic_cfg(tmp_path: Path) -> Config:
    return alembic_config(tmp_path / "migrate.db")


def _columns(conn: Connection) -> list[str]:
    return [row[1] for row in conn.execute(text("PRAGMA table_info(libraries)"))]


def test_drop_default_mosaic(alembic_cfg: Config) -> None:
    command.upgrade(alembic_cfg, _PREVIOUS)
    url = alembic_cfg.get_main_option("sqlalchemy.url")
    assert url is not None
    engine = create_engine(url)
    with engine.connect() as conn:
        assert "default_mosaic" in _columns(conn)
        names = conn.execute(text("SELECT COUNT(*) FROM libraries")).scalar_one()

    command.upgrade(alembic_cfg, _TARGET)
    with engine.connect() as conn:
        assert "default_mosaic" not in _columns(conn)
        assert conn.execute(text("SELECT COUNT(*) FROM libraries")).scalar_one() == names

    command.downgrade(alembic_cfg, _PREVIOUS)
    with engine.connect() as conn:
        assert "default_mosaic" in _columns(conn)
