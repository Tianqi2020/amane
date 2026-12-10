"""迁移: 分类实体新增比对键列并按当前名字回填存量行."""

from pathlib import Path

import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy import create_engine, text

from tests.helpers import alembic_config

_PREVIOUS = "f3a91c7d2b46"
_TARGET = "c5357be46fb2"

_TABLES = ("actors", "tags", "studios", "publishers", "series")


@pytest.fixture
def alembic_cfg(tmp_path: Path) -> Config:
    return alembic_config(tmp_path / "migrate.db")


def test_match_key_backfill_and_downgrade(alembic_cfg: Config) -> None:
    command.upgrade(alembic_cfg, _PREVIOUS)
    url = alembic_cfg.get_main_option("sqlalchemy.url")
    assert url is not None
    engine = create_engine(url)
    with engine.begin() as conn:
        for table in _TABLES:
            conn.execute(
                text(f"INSERT INTO {table} (name, created_at, updated_at) VALUES (:n, '2026-01-01', '2026-01-01')"),
                [
                    {"n": "ＡＢ Ｃ"},
                    {"n": "SWITCH（SWITCH）"},
                    {"n": "ワンズファクトリー"},
                    {"n": "3P、4P​"},
                    {"n": "4時間以上"},
                ],
            )
        actor_id = conn.execute(text("SELECT id FROM actors LIMIT 1")).scalar_one()
        conn.execute(
            text(
                "INSERT INTO actor_aliases (actor_id, name, position, created_at, updated_at) "
                "VALUES (:a, '三上 悠亜', 0, '2026-01-01', '2026-01-01')"
            ),
            {"a": actor_id},
        )

    command.upgrade(alembic_cfg, _TARGET)

    with engine.connect() as conn:
        for table in _TABLES:
            assert dict(conn.execute(text(f"SELECT name, match_key FROM {table}")).all()) == {
                "ＡＢ Ｃ": "abc",
                "SWITCH（SWITCH）": "switch(switch)",
                "ワンズファクトリー": "ワンズファクトリー",
                "3P、4P​": "3p4p",
                "4時間以上": "4时间以上",
            }
        assert conn.execute(text("SELECT match_key FROM actor_aliases")).scalar_one() == "三上悠亜"
        # ADD COLUMN 不重建表, 展示名的唯一索引必须保留.
        sql = conn.execute(text("SELECT sql FROM sqlite_master WHERE name = 'ix_studios_name'")).scalar_one()
        assert "UNIQUE" in sql

    command.downgrade(alembic_cfg, _PREVIOUS)
    with engine.connect() as conn:
        columns = [row[1] for row in conn.execute(text("PRAGMA table_info(studios)")).all()]
        assert "match_key" not in columns
    engine.dispose()
