"""(fork) 迁移的退回与重放: 降级还原结构、删过数据的降级报清楚的错、迁移不引用会变的应用代码."""

from __future__ import annotations

import ast
from pathlib import Path

import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy import Engine, create_engine, text

import amane.db.migrations
from tests.helpers import alembic_config

_VERSIONS = Path(amane.db.migrations.__path__[0]) / "versions"

#: 已知依赖现行代码的迁移 (清单与差别见 docs/dev/database.md), 名单不再增加. 上游文件不改, 改了同步时冲突.
#: 上游, 依赖的函数 fork 改过: 旧库升级结果可能与上游不同.
_UPSTREAM_CHANGED_BY_FORK = {
    "0980003004e2": {"amane.parsing"},
    "136fd7914700": {"amane.parsing"},
    "1ed95d44b077": {"amane.parsing"},
    "4e95bf93b0c6": {"amane.parsing"},
    "6940e4cf8a80": {"amane.parsing"},
    "8dbd0fa0905e": {"amane.parsing"},
    "9054ebacea29": {"amane.parsing"},
    "dc04a8ae624e": {"amane.parsing"},
    "e06def65f72a": {"amane.parsing"},
    "ea2ffb776110": {"amane.parsing"},
}
#: 上游, 依赖现行代码但目前与上游结果一致.
_UPSTREAM_SAME_RESULT = {
    "05ee7dd4c06d": {"amane.db.models", "amane.enums", "amane.parsing"},
    "c1334030b9f1": {"amane.utils.path"},
    "fba1fbdf3649": {"amane.utils.path"},
}
#: fork 的比对键迁移: 规则已是内置快照, 只用 zhconv 的简繁词表.
_FORK_WORDLIST_ONLY = {
    "c5357be46fb2": {"amane.utils"},
    "d7a41c9e5b28": {"amane.utils"},
}


def test_no_new_migration_imports_app_code() -> None:
    """Q367."""
    found: dict[str, set[str]] = {}
    for path in _VERSIONS.glob("*.py"):
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            if isinstance(node, ast.ImportFrom):
                modules = ["amane." if node.level else node.module or ""]
            elif isinstance(node, ast.Import):
                modules = [alias.name for alias in node.names]
            else:
                continue
            if app := {m for m in modules if m.split(".")[0] == "amane"}:
                found.setdefault(path.name.split("_")[0], set()).update(app)
    assert found == _UPSTREAM_CHANGED_BY_FORK | _UPSTREAM_SAME_RESULT | _FORK_WORDLIST_ONLY


@pytest.fixture
def alembic_cfg(tmp_path: Path) -> Config:
    return alembic_config(tmp_path / "migrate.db")


def _engine(cfg: Config) -> Engine:
    url = cfg.get_main_option("sqlalchemy.url")
    assert url is not None
    return create_engine(url)


def _schema(engine: Engine) -> dict[str, str]:
    with engine.connect() as conn:
        return dict(conn.execute(text("SELECT name, sql FROM sqlite_master WHERE sql IS NOT NULL")).tuples().all())


def _columns(engine: Engine, table: str) -> set[tuple[object, ...]]:
    """列定义 (不含次序)."""
    with engine.connect() as conn:
        return {tuple(row[1:]) for row in conn.execute(text(f"PRAGMA table_xinfo({table})"))}


def _version(engine: Engine) -> str:
    with engine.connect() as conn:
        return conn.execute(text("SELECT version_num FROM alembic_version")).scalar_one()


def test_lineage_pointer_round_trip_keeps_schema(alembic_cfg: Config) -> None:
    """Q367."""
    previous, target = "666eb4005246", "e1f4a9c7b3d2"
    engine = _engine(alembic_cfg)
    command.upgrade(alembic_cfg, previous)
    before = _schema(engine)
    assert "COLLATE NOCASE" in before["ix_metadata_number"]
    assert "DESC" in before["ix_metadata_updated_at_id"]
    command.upgrade(alembic_cfg, target)
    after = _schema(engine)

    command.downgrade(alembic_cfg, previous)
    assert _schema(engine) == before
    command.upgrade(alembic_cfg, target)
    assert _schema(engine) == after
    engine.dispose()


def test_series_merge_downgrade_refuses_when_works_exist(alembic_cfg: Config) -> None:
    """Q367."""
    previous, target = "e7c2a9d41b58", "c4b12e7a9d35"
    engine = _engine(alembic_cfg)
    command.upgrade(alembic_cfg, previous)
    before = _schema(engine)
    command.upgrade(alembic_cfg, target)
    assert _schema(engine) == before  # 只改数据
    # 空库没丢过东西, 可以往返
    command.downgrade(alembic_cfg, previous)
    command.upgrade(alembic_cfg, target)
    assert _schema(engine) == before

    with engine.begin() as conn:
        conn.execute(
            text(
                "INSERT INTO series_catalogs (id, dmm_series_id, name, initialized, created_at) "
                "VALUES (1, '1', 's', 1, CURRENT_TIMESTAMP)"
            )
        )
        conn.execute(
            text(
                "INSERT INTO series_catalog_works (catalog_id, number, actors, first_seen_at, is_new, in_source, "
                "kind, kind_version, category_ids, traits_checked) "
                "VALUES (1, 'ABC-001', '[]', CURRENT_TIMESTAMP, 0, 1, 'ORIGINAL', 1, '[]', 0)"
            )
        )
    with pytest.raises(RuntimeError, match="pre-migrate"):
        command.downgrade(alembic_cfg, previous)
    assert _version(engine) == target
    command.upgrade(alembic_cfg, target)
    assert _schema(engine) == before
    engine.dispose()


_TEMPLATE_FIELDS = "id, video_template, nfo_template, poster_template, cd_suffix_template"


def test_path_template_downgrade_restores_templates(alembic_cfg: Config) -> None:
    """Q367."""
    previous, target = "099436e749d6", "c3d8f95d2198"
    engine = _engine(alembic_cfg)
    command.upgrade(alembic_cfg, previous)
    columns = _columns(engine, "libraries")
    old_rows = [
        (1, "{number}/{number}{definition}{mosaic}.{ext}", "{number}{mosaic}.nfo", "{definition}.jpg", "-part{cd}"),
        (2, "{studio}/{number}.{ext}", None, None, ""),
        (3, "{number}", None, None, "-CD{cd}"),
    ]
    with engine.begin() as conn:
        for row_id, video, nfo, poster, suffix in old_rows:
            conn.execute(
                text(
                    "INSERT INTO libraries (id, name, path, recursive, patterns, video_template, nfo_template, "
                    "poster_template, cd_suffix_template) "
                    "VALUES (:id, :name, :name, 1, '[]', :video, :nfo, :poster, :suffix)"
                ),
                {"id": row_id, "name": f"l{row_id}", "video": video, "nfo": nfo, "poster": poster, "suffix": suffix},
            )
    query = text(f"SELECT {_TEMPLATE_FIELDS} FROM libraries ORDER BY id")

    command.upgrade(alembic_cfg, target)
    upgraded = _schema(engine)
    with engine.connect() as conn:
        first = conn.execute(text("SELECT video_template FROM libraries WHERE id = 1")).scalar_one()
    assert first == "{number}/{number}{def?}{mosaic?}[-part{cd?}][-{sub?}].{ext}"

    command.downgrade(alembic_cfg, previous)
    assert _columns(engine, "libraries") == columns
    with engine.connect() as conn:
        assert [tuple(row) for row in conn.execute(query)] == old_rows
    command.upgrade(alembic_cfg, target)
    assert _schema(engine) == upgraded
    engine.dispose()
