"""迁移: identity_reviews 加 kind, 唯一键改为 (media_file_id, kind); 存量行归 nfo, 片长不符归 duration."""

from pathlib import Path

import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy import create_engine, text
from sqlalchemy.exc import IntegrityError

from tests.helpers import alembic_config

# scrape_provenance; 其前一版 06c77c47af29 (task_groups) 给 identity_reviews 加了 group_id 列与索引.
_PREVIOUS = "1c9337b0a2c3"
_TARGET = "b3d91c7a2e45"

# 原生连接默认不强制外键: 不必为这张表造出整条父行链.
_INSERT = (
    "INSERT INTO identity_reviews (media_file_id, metadata_id, verdict, reason, difference_reasons, differences, "
    "status, created_at, updated_at, group_id) VALUES (:media, 1, :verdict, 'r', '[]', '[]', 'PENDING', "
    "CURRENT_TIMESTAMP, CURRENT_TIMESTAMP, :group)"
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
        conn.execute(text(_INSERT), {"media": 1, "verdict": "NO", "group": 7})
        conn.execute(text(_INSERT), {"media": 2, "verdict": "UNAVAILABLE", "group": None})
        conn.execute(text(_INSERT), {"media": 3, "verdict": "DURATION", "group": 9})  # 此前混在旧表里的「片长不符」

    command.upgrade(alembic_cfg, _TARGET)

    with engine.begin() as conn:
        rows = conn.execute(text("SELECT media_file_id, kind, verdict, group_id FROM identity_reviews ORDER BY id"))
        assert rows.all() == [
            (1, "NFO", "NO", 7),
            (2, "NFO", "UNAVAILABLE", None),
            (3, "DURATION", "DURATION", 9),  # 回填: 片长不符归 kind=DURATION; 任务分组照搬
        ]
        # 重建表后外键 (级联删除) 与索引都还在.
        foreign_keys = {(row[2], row[6]) for row in conn.execute(text("PRAGMA foreign_key_list(identity_reviews)"))}
        assert foreign_keys == {("media_files", "CASCADE"), ("metadata", "CASCADE")}
        # 同一个文件可以再有一条片长审核, 同种来源仍只能一条.
        conn.execute(text(_INSERT_KIND), {"media": 1, "kind": "DURATION", "verdict": "DURATION"})
        assert conn.execute(text("SELECT count(*) FROM identity_reviews WHERE media_file_id = 1")).scalar() == 2
        indexes = {row[1] for row in conn.execute(text("PRAGMA index_list(identity_reviews)"))}
        assert {
            "ix_identity_reviews_status",
            "ix_identity_reviews_metadata_id",
            "ix_identity_reviews_group_id",
        } <= indexes
    with pytest.raises(IntegrityError), engine.begin() as conn:
        conn.execute(text(_INSERT_KIND), {"media": 1, "kind": "DURATION", "verdict": "DURATION"})

    command.downgrade(alembic_cfg, _PREVIOUS)
    with engine.connect() as conn:
        # 回到每个文件一行: 片长审核 (可再生的派生记录) 丢弃, 旧 NFO 审核保留.
        assert conn.execute(
            text("SELECT media_file_id, verdict, group_id FROM identity_reviews ORDER BY id")
        ).all() == [
            (1, "NO", 7),
            (2, "UNAVAILABLE", None),
        ]
        foreign_keys = {(row[2], row[6]) for row in conn.execute(text("PRAGMA foreign_key_list(identity_reviews)"))}
        assert foreign_keys == {("media_files", "CASCADE"), ("metadata", "CASCADE")}
        indexes = {row[1] for row in conn.execute(text("PRAGMA index_list(identity_reviews)"))}
        assert {
            "ix_identity_reviews_status",
            "ix_identity_reviews_metadata_id",
            "ix_identity_reviews_group_id",
        } <= indexes
    # 再降到 task_groups 之前: 06c77c47af29 的降级删 group_id 索引与列, 重建后的表要能让它照常执行.
    command.downgrade(alembic_cfg, "f139729271a5")
    with engine.connect() as conn:
        columns = {row[1] for row in conn.execute(text("PRAGMA table_info(identity_reviews)"))}
        assert "group_id" not in columns
    engine.dispose()
