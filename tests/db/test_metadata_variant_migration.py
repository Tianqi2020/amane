"""迁移: Metadata 加 variant 列, 唯一索引改为 (number COLLATE NOCASE, variant); 已有行不动."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy import create_engine, text
from sqlalchemy.exc import IntegrityError

from tests.helpers import alembic_config

_PREVIOUS = "7192fb1c478c"
_TARGET = "d0a4b621e0f5"


@pytest.fixture
def alembic_cfg(tmp_path: Path) -> Config:
    return alembic_config(tmp_path / "migrate.db")


def _insert_metadata(conn: Any, *, number: str, title: str, variant: str | None = None) -> int:
    columns = "number, title, actors, directors, tags, poster_urls, thumb_urls, trailer_urls, "
    values = ":number, :title, '[]', '[]', '[]', '[]', '[]', '[]', "
    if variant is not None:
        columns += "variant, "
        values += ":variant, "
    result = conn.execute(
        text(
            f"INSERT INTO metadata ({columns}extrafanart_urls, scores, external_ids, source_urls, "
            "field_sources, raw, locked_fields, created_at, updated_at) "
            f"VALUES ({values}'{{}}', '{{}}', '{{}}', '{{}}', '{{}}', '{{}}', '[]', "
            "CURRENT_TIMESTAMP, CURRENT_TIMESTAMP)"
        ),
        {"number": number, "title": title, "variant": variant},
    )
    return int(result.lastrowid)


def test_variant_migration_keeps_rows_and_allows_siblings(alembic_cfg: Config) -> None:
    command.upgrade(alembic_cfg, _PREVIOUS)
    url = alembic_cfg.get_main_option("sqlalchemy.url")
    assert url is not None
    engine = create_engine(url)
    with engine.begin() as conn:
        legacy_id = _insert_metadata(conn, number="ABC-001", title="Legacy")
        before = conn.execute(text("SELECT * FROM metadata WHERE id = :id"), {"id": legacy_id}).mappings().one()

    command.upgrade(alembic_cfg, _TARGET)

    with engine.begin() as conn:
        after = conn.execute(text("SELECT * FROM metadata WHERE id = :id"), {"id": legacy_id}).mappings().one()
        assert after["variant"] == ""
        assert {k: v for k, v in after.items() if k != "variant"} == dict(before)
        index_sql = conn.execute(text("SELECT sql FROM sqlite_master WHERE name = 'ix_metadata_number'")).scalar_one()
        assert "UNIQUE" in index_sql and "COLLATE NOCASE" in index_sql and "variant" in index_sql

        # 同号不同 variant 可以并存 (号的大小写不敏感), 同号同 variant 违反唯一.
        _insert_metadata(conn, number="abc-001", title="Second", variant="2009")
    with pytest.raises(IntegrityError), engine.begin() as conn:
        _insert_metadata(conn, number="Abc-001", title="Dup", variant="2009")
    with pytest.raises(IntegrityError), engine.begin() as conn:
        _insert_metadata(conn, number="ABC-001", title="Dup main")

    engine.dispose()


def test_variant_downgrade_refuses_to_drop_siblings(alembic_cfg: Config) -> None:
    command.upgrade(alembic_cfg, _TARGET)
    url = alembic_cfg.get_main_option("sqlalchemy.url")
    assert url is not None
    engine = create_engine(url)
    with engine.begin() as conn:
        _insert_metadata(conn, number="ABC-001", title="Main")
        _insert_metadata(conn, number="ABC-001", title="Second", variant="2")

    with pytest.raises(RuntimeError, match="variant"):
        command.downgrade(alembic_cfg, _PREVIOUS)

    engine.dispose()


def test_variant_downgrade_restores_number_unique(alembic_cfg: Config) -> None:
    command.upgrade(alembic_cfg, _TARGET)
    url = alembic_cfg.get_main_option("sqlalchemy.url")
    assert url is not None
    engine = create_engine(url)
    with engine.begin() as conn:
        _insert_metadata(conn, number="ABC-001", title="Main")

    command.downgrade(alembic_cfg, _PREVIOUS)

    with engine.connect() as conn:
        index_sql = conn.execute(text("SELECT sql FROM sqlite_master WHERE name = 'ix_metadata_number'")).scalar_one()
        assert "UNIQUE" in index_sql and "COLLATE NOCASE" in index_sql and "variant" not in index_sql
        updated_sql = conn.execute(
            text("SELECT sql FROM sqlite_master WHERE name = 'ix_metadata_updated_at_id'")
        ).scalar_one()
        assert "updated_at DESC" in updated_sql
    engine.dispose()
