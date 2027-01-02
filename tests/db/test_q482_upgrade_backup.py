"""(fork) Q482: 独立库改结构前先备份. 只用来源库的公开开法, 不碰备份模块."""

import sqlite3
from contextlib import closing
from pathlib import Path

import pytest

from amane.sources import store


@pytest.mark.asyncio
async def test_q482_opening_an_older_sources_db_leaves_a_backup(tmp_path: Path) -> None:
    """Q482: 旧版来源库被打开升级时, 数据目录的 backups 里留下升级前的那一份."""
    path = tmp_path / store.SOURCES_DB_NAME
    made = store.SourcesStore(path)
    await made.connection()
    await made.close()
    older = store.SCHEMA_VERSION - 1
    with closing(sqlite3.connect(path)) as conn:
        conn.execute(f"PRAGMA user_version = {older}")

    opened = store.SourcesStore(path)
    await opened.connection()
    await opened.close()

    backups = list((tmp_path / "backups").glob(f"{path.name}.pre-migrate-*.bak"))
    assert len(backups) == 1
    with closing(sqlite3.connect(backups[0])) as conn:
        assert conn.execute("PRAGMA user_version").fetchone()[0] == older
