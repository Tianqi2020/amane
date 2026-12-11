"""metadata.lineage_judgment_id 与 identity_reviews.prev_state 迁移: 往返、旧值映射、released 标记清理."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy import create_engine, inspect, text

from tests.helpers import alembic_config

PREVIOUS, TARGET = "d7a3e9b1c4f6", "e1f4a9c7b3d2"

_META = (
    "INSERT INTO metadata (id, number, content_type, tags, actors, directors, poster_urls, thumb_urls, trailer_urls, "
    "extrafanart_urls, scores, external_ids, source_urls, field_sources, raw, locked_fields, created_at, updated_at) "
    "VALUES (1, 'OLD-1', 'MOSAIC', '[]', '[]', '[]', '[]', '[]', '[]', '{}', '{}', '{}', '{}', '{}', :raw, '[]', "
    "CURRENT_TIMESTAMP, CURRENT_TIMESTAMP)"
)


@pytest.fixture
def alembic_cfg(tmp_path: Path) -> Config:
    return alembic_config(tmp_path / "migrate.db")


def test_upgrade_adds_columns_and_downgrade_maps_values_back(alembic_cfg: Config) -> None:
    command.upgrade(alembic_cfg, PREVIOUS)
    url = alembic_cfg.get_main_option("sqlalchemy.url")
    assert url is not None
    engine = create_engine(url)
    command.upgrade(alembic_cfg, TARGET)
    with engine.connect() as conn:
        assert "lineage_judgment_id" in {c["name"] for c in inspect(conn).get_columns("metadata")}
        assert "prev_state" in {c["name"] for c in inspect(conn).get_columns("identity_reviews")}
    raw = {
        "dmm": {"title": "a", "_identity": {"state": "released", "at": "t"}},
        "javbus": {"title": "b", "_identity": {"state": "excluded", "at": "t"}},
    }
    with engine.begin() as conn:
        conn.execute(text(_META), {"raw": json.dumps(raw)})
        for rid, resolution in ((1, "NFO"), (2, "ONLINE"), (3, "CONFIRMED")):
            conn.execute(
                text(
                    "INSERT INTO identity_reviews (id, media_file_id, kind, metadata_id, verdict, reason, "
                    "difference_reasons, differences, status, resolution, created_at, updated_at) "
                    "VALUES (:id, :id, 'NFO', 1, 'NO', '', '[]', '[]', 'RESOLVED', :res, CURRENT_TIMESTAMP, CURRENT_TIMESTAMP)"
                ),
                {"id": rid, "res": resolution},
            )

    command.downgrade(alembic_cfg, PREVIOUS)

    with engine.connect() as conn:
        assert {r[0] for r in conn.execute(text("SELECT resolution FROM identity_reviews"))} == {"CONFIRMED"}
        saved = json.loads(conn.execute(text("SELECT raw FROM metadata WHERE id = 1")).scalar_one())
        assert "_identity" not in saved["dmm"] and saved["dmm"]["title"] == "a"  # 只删标记, 不动数据
        assert saved["javbus"]["_identity"]["state"] == "excluded"
        assert "lineage_judgment_id" not in {c["name"] for c in inspect(conn).get_columns("metadata")}
    command.upgrade(alembic_cfg, TARGET)  # 往返
    engine.dispose()
