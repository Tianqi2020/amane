"""迁移: identity_reviews 加 kind, 唯一键改为 (media_file_id, kind); 存量行归 nfo, 片长不符归 duration."""

from pathlib import Path

import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy import create_engine, text
from sqlalchemy.exc import IntegrityError

from tests.helpers import alembic_config

_PREVIOUS = "4898f6ec5482"
_TARGET = "b3d91c7a2e45"

# 原生连接默认不强制外键: 不必为这张表造出整条父行链.
_INSERT = (
    "INSERT INTO identity_reviews (media_file_id, metadata_id, verdict, reason, difference_reasons, differences, "
    "status, created_at, updated_at) VALUES (:media, 1, :verdict, 'r', '[]', '[]', 'PENDING', "
    "CURRENT_TIMESTAMP, CURRENT_TIMESTAMP)"
)
_INSERT_KIND = (
    "INSERT INTO identity_reviews (media_file_id, kind, metadata_id, verdict, reason, difference_reasons, "
    "differences, status, created_at, updated_at) VALUES (:media, :kind, 1, :verdict, 'r', '[]', '[]', "
    "'PENDING', CURRENT_TIMESTAMP, CURRENT_TIMESTAMP)"
)


@pytest.fixture
def alembic_cfg(tmp_path: Path) -> Config:
    return alembic_config(tmp_path / "migrate.db")


def test_kind_migration_keeps_rows_and_allows_two_kinds_per_file(alembic_cfg: Config) -> None:
    command.upgrade(alembic_cfg, _PREVIOUS)
    url = alembic_cfg.get_main_option("sqlalchemy.url")
    assert url is not None
    engine = create_engine(url)
    with engine.begin() as conn:
        conn.execute(text(_INSERT), {"media": 1, "verdict": "NO"})
        conn.execute(text(_INSERT), {"media": 2, "verdict": "UNAVAILABLE"})

    command.upgrade(alembic_cfg, _TARGET)

    with engine.begin() as conn:
        assert conn.execute(text("SELECT media_file_id, kind, verdict FROM identity_reviews ORDER BY id")).all() == [
            (1, "NFO", "NO"),
            (2, "NFO", "UNAVAILABLE"),
        ]
        # 同一个文件可以再有一条片长审核, 同种来源仍只能一条.
        conn.execute(text(_INSERT_KIND), {"media": 1, "kind": "DURATION", "verdict": "DURATION"})
        indexes = {row[1] for row in conn.execute(text("PRAGMA index_list(identity_reviews)"))}
        assert {"ix_identity_reviews_status", "ix_identity_reviews_metadata_id"} <= indexes
    with pytest.raises(IntegrityError), engine.begin() as conn:
        conn.execute(text(_INSERT_KIND), {"media": 1, "kind": "DURATION", "verdict": "DURATION"})

    command.downgrade(alembic_cfg, _PREVIOUS)
    with engine.connect() as conn:
        # 回到每个文件一行: 片长审核 (可再生的派生记录) 丢弃, 旧 NFO 审核保留.
        assert conn.execute(text("SELECT media_file_id, verdict FROM identity_reviews ORDER BY id")).all() == [
            (1, "NO"),
            (2, "UNAVAILABLE"),
        ]
    engine.dispose()
