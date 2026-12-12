"""迁移: facet_rules 加 origin (旧行迁成 manual)、evidence (可空) 与带索引的 source_key; 回退只删列、保留行."""

from __future__ import annotations

from pathlib import Path

import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy import create_engine, inspect, text

from tests.helpers import alembic_config

_PREVIOUS = "e1f4a9c7b3d2"
_TARGET = "a7c3e9d15b42"

_INSERT = (
    "INSERT INTO facet_rules (kind, source_name, action, target_name, created_at, updated_at) "
    "VALUES ('STUDIO', :name, 'ALIAS', :target, CURRENT_TIMESTAMP, CURRENT_TIMESTAMP)"
)


@pytest.fixture
def alembic_cfg(tmp_path: Path) -> Config:
    return alembic_config(tmp_path / "migrate.db")


def test_old_rules_become_manual(alembic_cfg: Config) -> None:
    command.upgrade(alembic_cfg, _PREVIOUS)
    url = alembic_cfg.get_main_option("sqlalchemy.url")
    assert url is not None
    engine = create_engine(url)
    with engine.begin() as conn:
        conn.execute(text(_INSERT), {"name": "旧规则", "target": "Old"})

    command.upgrade(alembic_cfg, _TARGET)

    with engine.connect() as conn:
        columns = {c["name"]: c for c in inspect(conn).get_columns("facet_rules")}
        assert columns["origin"]["nullable"] is False and columns["evidence"]["nullable"] is True
        row = conn.execute(text("SELECT origin, evidence, target_name FROM facet_rules")).one()
        assert (row[0], row[1], row[2]) == ("MANUAL", None, "Old")
        # 唯一约束与索引保留 (batch 重建不丢).
        names = {i["name"] for i in inspect(conn).get_indexes("facet_rules")}
        assert {"ix_facet_rules_kind", "ix_facet_rules_source_name", "ix_facet_rules_source_key"} <= names
        assert columns["source_key"]["nullable"] is True
    with engine.begin() as conn:
        conn.execute(text(_INSERT), {"name": "新规则", "target": "New"})
    with engine.connect() as conn:
        assert (
            conn.execute(text("SELECT origin FROM facet_rules WHERE source_name = '新规则'")).scalar_one() == "MANUAL"
        )
    engine.dispose()


def test_downgrade_drops_only_the_columns_and_keeps_every_row(alembic_cfg: Config) -> None:
    command.upgrade(alembic_cfg, _TARGET)
    url = alembic_cfg.get_main_option("sqlalchemy.url")
    assert url is not None
    engine = create_engine(url)
    with engine.begin() as conn:
        conn.execute(text(_INSERT), {"name": "手动", "target": "M"})
        conn.execute(text(_INSERT), {"name": "自动", "target": "A"})
        conn.execute(
            text(
                "UPDATE facet_rules SET origin = 'R18DEV', source_key = 'zidong', "
                "evidence = '{\"table\": \"derived_maker\"}' WHERE source_name = '自动'"
            )
        )

    command.downgrade(alembic_cfg, _PREVIOUS)

    with engine.connect() as conn:
        columns = {c["name"] for c in inspect(conn).get_columns("facet_rules")}
        assert not {"origin", "evidence", "source_key"} & columns
        assert "ix_facet_rules_source_key" not in {i["name"] for i in inspect(conn).get_indexes("facet_rules")}
        # 自动规则变成普通 alias, 不删: 库里已改成显示名的实体还在, 删了新刮的片会带着旧名回来.
        rows = conn.execute(text("SELECT source_name, target_name FROM facet_rules ORDER BY source_name")).all()
        assert [tuple(r) for r in rows] == [("手动", "M"), ("自动", "A")]
    engine.dispose()
