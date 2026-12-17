"""迁移: forum_links 加三列二维码解码结果 (全可空), 存量行原样保留, decode_status 为空等待补解码."""

from __future__ import annotations

from typing import TYPE_CHECKING

import pytest
from alembic import command
from sqlalchemy import create_engine, inspect, text

from tests.helpers import alembic_config

if TYPE_CHECKING:
    from pathlib import Path

    from alembic.config import Config

_PREVIOUS = "76959a3891ff"
_TARGET = "c3a81f5d2e94"


@pytest.fixture
def alembic_cfg(tmp_path: Path) -> Config:
    return alembic_config(tmp_path / "migrate.db")


def test_adds_nullable_columns_and_keeps_existing_rows(alembic_cfg: Config) -> None:
    command.upgrade(alembic_cfg, _PREVIOUS)
    url = alembic_cfg.get_main_option("sqlalchemy.url")
    assert url is not None
    engine = create_engine(url)
    with engine.begin() as conn:
        conn.execute(
            text(
                "INSERT INTO forum_links (number, resource_id, source, value, created_at) "
                "VALUES ('SSIS-961', 'r1', 'baidu_qr', 'forum-downloads/a.png', CURRENT_TIMESTAMP)"
            )
        )
    command.upgrade(alembic_cfg, _TARGET)
    with engine.begin() as conn:
        columns = {c["name"]: c for c in inspect(conn).get_columns("forum_links")}
        row = conn.execute(
            text("SELECT number, value, decode_status, decoded_url, decoded_code FROM forum_links")
        ).one()
    assert all(columns[name]["nullable"] for name in ("decode_status", "decoded_url", "decoded_code"))
    assert tuple(row) == ("SSIS-961", "forum-downloads/a.png", None, None, None)
    command.downgrade(alembic_cfg, _PREVIOUS)
    with engine.begin() as conn:
        assert "decode_status" not in {c["name"] for c in inspect(conn).get_columns("forum_links")}
