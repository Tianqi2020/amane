"""迁移: 系列清单记下各作品被哪个网站的一览列出, 并能记住选中的来源网站."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy import create_engine, text

from tests.helpers import alembic_config

_PREVIOUS = "659ac7cc9ec5"
_TARGET = "4bb83b9c3c2b"


@pytest.fixture
def alembic_cfg(tmp_path: Path) -> Config:
    return alembic_config(tmp_path / "migrate.db")


def _seed(alembic_cfg: Config, works: list[tuple[str, int]]) -> str:
    command.upgrade(alembic_cfg, _PREVIOUS)
    url = alembic_cfg.get_main_option("sqlalchemy.url")
    assert url is not None
    engine = create_engine(url)
    with engine.begin() as conn:
        conn.execute(
            text(
                "INSERT INTO series_catalogs (id, dmm_series_id, name, initialized, created_at) "
                "VALUES (1, '1', '系列', 1, CURRENT_TIMESTAMP)"
            )
        )
        for number, in_source in works:
            conn.execute(
                text(
                    "INSERT INTO series_catalog_works (catalog_id, number, actors, first_seen_at, "
                    "is_new, in_source, kind, kind_version, category_ids, traits_checked) "
                    "VALUES (1, :n, '[]', CURRENT_TIMESTAMP, 0, :s, 'ORIGINAL', 1, '[]', 0)"
                ),
                {"n": number, "s": in_source},
            )
    engine.dispose()
    return url


@pytest.mark.parametrize(
    ("works", "expected"),
    [
        ([("AB-001", 1), ("AB-002", 0)], {"AB-001": {"dmm": True}, "AB-002": {"dmm": False}}),
        ([], {}),
    ],
)
def test_backfills_dmm_listing(
    alembic_cfg: Config, works: list[tuple[str, int]], expected: dict[str, dict[str, bool]]
) -> None:
    url = _seed(alembic_cfg, works)

    command.upgrade(alembic_cfg, _TARGET)

    engine = create_engine(url)
    with engine.connect() as conn:
        found = {n: json.loads(v) for n, v in conn.execute(text("SELECT number, listed_on FROM series_catalog_works"))}
        catalog = conn.execute(
            text("SELECT shown_sources, mgstage_series, mgstage_initialized FROM series_catalogs")
        ).one()
    engine.dispose()
    assert found == expected
    # 没选过来源、没认出 MGStage 系列: 打开时现算.
    assert tuple(catalog) == (None, None, 0)


def test_downgrade_drops_columns(alembic_cfg: Config) -> None:
    url = _seed(alembic_cfg, [("AB-001", 1)])
    command.upgrade(alembic_cfg, _TARGET)

    command.downgrade(alembic_cfg, _PREVIOUS)

    engine = create_engine(url)
    with engine.connect() as conn:
        work_cols = {r[1] for r in conn.execute(text("PRAGMA table_info(series_catalog_works)"))}
        catalog_cols = {r[1] for r in conn.execute(text("PRAGMA table_info(series_catalogs)"))}
        count = conn.execute(text("SELECT COUNT(*) FROM series_catalog_works")).scalar_one()
    engine.dispose()
    assert "listed_on" not in work_cols
    assert {"shown_sources", "mgstage_series", "mgstage_initialized"}.isdisjoint(catalog_cols)
    assert count == 1
