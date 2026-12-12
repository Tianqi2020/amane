"""迁移: Metadata.user_locked_fields 以 NOT NULL + '[]' 入库并回填存量行; 降级不动索引, 有同号不同 variant 的兄弟条目也能降."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy import create_engine, inspect, text

from tests.helpers import alembic_config

_PREVIOUS = "e1f4a9c7b3d2"
_TARGET = "5d2b8f4a6c19"


@pytest.fixture
def alembic_cfg(tmp_path: Path) -> Config:
    return alembic_config(tmp_path / "migrate.db")


def _insert_metadata(conn: Any, *, number: str, title: str, variant: str = "") -> int:
    result = conn.execute(
        text(
            "INSERT INTO metadata (number, variant, title, actors, directors, tags, studio, publisher, series, "
            "poster_urls, thumb_urls, trailer_urls, extrafanart_urls, scores, external_ids, source_urls, "
            "field_sources, raw, created_at, updated_at) "
            "VALUES (:number, :variant, :title, '[]', '[]', '[]', NULL, NULL, NULL, "
            "'[]', '[]', '[]', '{}', '{}', '{}', '{}', '{}', '{}', "
            "CURRENT_TIMESTAMP, CURRENT_TIMESTAMP)"
        ),
        {"number": number, "variant": variant, "title": title},
    )
    return int(result.lastrowid)


def _index_sql(conn: Any, name: str) -> str:
    sql = conn.execute(
        text("SELECT sql FROM sqlite_master WHERE type='index' AND name = :name"), {"name": name}
    ).scalar_one()
    assert isinstance(sql, str)
    return sql


def test_user_locked_fields_backfill_and_default(alembic_cfg: Config) -> None:
    command.upgrade(alembic_cfg, _PREVIOUS)

    url = alembic_cfg.get_main_option("sqlalchemy.url")
    assert url is not None
    engine = create_engine(url)
    with engine.begin() as conn:
        legacy_id = _insert_metadata(conn, number="ABC-001", title="Legacy")

    command.upgrade(alembic_cfg, _TARGET)

    with engine.connect() as conn:
        columns = {column["name"]: column for column in inspect(conn).get_columns("metadata")}
        assert columns["user_locked_fields"]["nullable"] is False
        legacy = conn.execute(
            text("SELECT user_locked_fields FROM metadata WHERE id = :id"), {"id": legacy_id}
        ).scalar_one()
        assert legacy == "[]"
        # ADD COLUMN 不重建表: 号码 + variant 的大小写不敏感唯一索引原样.
        index_sql = _index_sql(conn, "ix_metadata_number")
        assert "UNIQUE" in index_sql and "COLLATE NOCASE" in index_sql and "variant" in index_sql

    # 新写入不给该列时由 server_default 填充.
    with engine.begin() as conn:
        new_id = _insert_metadata(conn, number="ABC-002", title="New")
    with engine.connect() as conn:
        new = conn.execute(text("SELECT user_locked_fields FROM metadata WHERE id = :id"), {"id": new_id}).scalar_one()
        assert new == "[]"

    engine.dispose()


def test_user_locked_fields_downgrade_keeps_index_with_sibling_rows(alembic_cfg: Config) -> None:
    command.upgrade(alembic_cfg, _TARGET)

    url = alembic_cfg.get_main_option("sqlalchemy.url")
    assert url is not None
    engine = create_engine(url)
    with engine.begin() as conn:
        _insert_metadata(conn, number="ABC-003", title="主条目")
        _insert_metadata(conn, number="ABC-003", title="兄弟条目", variant="2020")  # 同号不同 variant

    command.downgrade(alembic_cfg, _PREVIOUS)

    with engine.connect() as conn:
        assert "user_locked_fields" not in {column["name"] for column in inspect(conn).get_columns("metadata")}
        index_sql = _index_sql(conn, "ix_metadata_number")
        assert "UNIQUE" in index_sql and "COLLATE NOCASE" in index_sql and "variant" in index_sql
        assert conn.execute(text("SELECT COUNT(*) FROM metadata WHERE number = 'ABC-003'")).scalar_one() == 2

    # 降级后再升级: 列回来, 值为默认.
    command.upgrade(alembic_cfg, _TARGET)
    with engine.connect() as conn:
        assert conn.execute(text("SELECT DISTINCT user_locked_fields FROM metadata")).scalars().all() == ["[]"]

    engine.dispose()
