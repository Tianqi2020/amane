"""迁移: 清单里同一部作品的多条并成一条."""

from __future__ import annotations

from pathlib import Path

import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy import create_engine, text

from tests.helpers import alembic_config

_PREVIOUS = "76959a3891ff"
_TARGET = "c4b12e7a9d35"


@pytest.fixture
def alembic_cfg(tmp_path: Path) -> Config:
    return alembic_config(tmp_path / "migrate.db")


def test_merge_same_work(alembic_cfg: Config) -> None:
    command.upgrade(alembic_cfg, _PREVIOUS)
    url = alembic_cfg.get_main_option("sqlalchemy.url")
    assert url is not None
    engine = create_engine(url)
    rows = [
        # (number, content_id, title, kind, kind_source)
        ("VDD-015", "24vdd015", "标题", "ORIGINAL", None),
        ("RDTD-174", "24vdd015", None, "ORIGINAL", None),
        ("55T28-582", "55t2800582", "T28", "ORIGINAL", None),
        ("T28-582", "55t2800582", "T28", "EDITION", "MANUAL"),
        ("RBD-910", "rbd00910", "奴", "ORIGINAL", None),
        ("RB-910", "4rb910", "奴", "ORIGINAL", None),
    ]
    with engine.begin() as conn:
        conn.execute(
            text(
                "INSERT INTO series_catalogs (id, dmm_series_id, name, initialized, created_at) "
                "VALUES (1, '1', '系列', 1, CURRENT_TIMESTAMP)"
            )
        )
        for number, cid, title, kind, source in rows:
            conn.execute(
                text(
                    "INSERT INTO series_catalog_works (catalog_id, number, content_id, title, actors, first_seen_at, "
                    "is_new, in_source, kind, kind_source, kind_version, category_ids, traits_checked) "
                    "VALUES (1, :n, :c, :t, '[]', CURRENT_TIMESTAMP, 0, 1, :k, :s, 1, '[]', 0)"
                ),
                {"n": number, "c": cid, "t": title, "k": kind, "s": source},
            )

    command.upgrade(alembic_cfg, _TARGET)

    with engine.connect() as conn:
        found = conn.execute(text("SELECT number, kind, kind_source FROM series_catalog_works ORDER BY number")).all()
    # 同 cid 并成一条; 人工种类带过来; RB-910 与 RBD-910 是两个 cid, 不并 (归种类判定).
    assert found == [
        ("RB-910", "ORIGINAL", None),
        ("RBD-910", "ORIGINAL", None),
        ("T28-582", "EDITION", "MANUAL"),
        ("VDD-015", "ORIGINAL", None),
    ]
    engine.dispose()
