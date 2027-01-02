"""(fork) Q373: r18 导入没成时删掉临时库. 网络与 PostgreSQL 都是假的."""

from __future__ import annotations

import asyncio
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

import pytest

from amane.config import R18Config
from amane.crawlers.r18dev import importer as importer_module
from amane.crawlers.r18dev.importer import R18Importer


class _Engine:
    """假的管理连接与引擎."""

    def connect(self) -> _Engine:
        return self

    async def __aenter__(self) -> _Engine:
        return self

    async def __aexit__(self, *_: object) -> None:
        return None

    async def execute(self, _statement: object, _params: object = None) -> MagicMock:
        result = MagicMock()
        result.scalar.return_value = True
        return result

    async def exec_driver_sql(self, _statement: str) -> None:
        return None

    async def dispose(self) -> None:
        return None


def _importer(monkeypatch: pytest.MonkeyPatch, databases: set[str], psql: BaseException) -> R18Importer:
    async def exists(_conn: object, name: str) -> bool:
        return name in databases

    async def create(_conn: object, name: str) -> None:
        databases.add(name)

    async def drop(_conn: object, name: str) -> None:
        databases.discard(name)

    async def quote(_conn: object, value: str) -> str:
        return f'"{value}"'

    for name, fake in (
        ("_db_exists", exists),
        ("_create_db", create),
        ("_drop_db", drop),
        ("_quote_ident", quote),
        ("_quote_literal", quote),
    ):
        monkeypatch.setattr(importer_module, name, fake)
    monkeypatch.setattr(importer_module, "create_async_engine", lambda *_a, **_k: _Engine())
    monkeypatch.setattr(importer_module, "_gunzip", lambda _src, dst: dst.write_text("select 1;"))

    async def download(_url: str, target: Path, **_: object) -> bool:
        target.write_bytes(b"x")
        return True

    web = MagicMock()
    web.download = download
    config = R18Config(dsn="postgresql://u:p@db.test/r18dev", download_url="https://dump.test/r18.sql.gz")
    importer = R18Importer(config, web)
    monkeypatch.setattr(importer, "fetch_remote_meta", AsyncMock(return_value=None))
    monkeypatch.setattr(importer, "_temp_db_name", AsyncMock(return_value="r18dev_import_42"))
    monkeypatch.setattr(importer, "_psql_import", AsyncMock(side_effect=psql))
    return importer


@pytest.mark.asyncio
async def test_q373_failed_import_leaves_no_temp_database(monkeypatch: pytest.MonkeyPatch) -> None:
    """Q373: psql 失败后临时库被删, 原库不动."""
    databases = {"r18dev"}
    ok, _, _ = await _importer(monkeypatch, databases, RuntimeError("psql")).run()
    assert not ok
    assert databases == {"r18dev"}


@pytest.mark.asyncio
async def test_q373_cancelled_import_leaves_no_temp_database(monkeypatch: pytest.MonkeyPatch) -> None:
    """Q373: 任务被取消时临时库同样删掉."""
    databases = {"r18dev"}
    with pytest.raises(asyncio.CancelledError):
        await _importer(monkeypatch, databases, asyncio.CancelledError()).run()
    assert databases == {"r18dev"}
