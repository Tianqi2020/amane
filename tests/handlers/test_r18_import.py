"""R18ImportHandler 测试 - 聚焦 ETag 状态持久化与跳过逻辑.

真实导入 (psql/PG) 不在单测覆盖: 这里 mock R18Importer.run 验证 handler 的编排与状态管理.
"""

import json

import pytest

from amane.config import R18Config
from amane.crawlers.r18dev import RemoteMeta
from amane.handlers import R18ImportHandler, R18ImportPayload
from tests.helpers import read_text, write_text


def _meta(etag: str = "abc") -> RemoteMeta:
    return RemoteMeta(filename="dump.sql.gz", size=100, etag=etag, file_url="https://x/dump.sql.gz")


@pytest.fixture(autouse=True)
def ensured(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """补建索引的调用记录 (不连数据库)."""
    calls: list[str] = []

    async def _ensure(self):
        calls.append(self.config.db_name)
        return []

    monkeypatch.setattr("amane.handlers.r18_import.R18Importer.ensure_indexes", _ensure)
    return calls


@pytest.fixture
def web_client():
    from unittest.mock import AsyncMock

    return AsyncMock()


class TestR18ImportHandler:
    @pytest.mark.asyncio(loop_scope="function")
    async def test_disabled_when_no_dsn(self, tmp_path, web_client):
        handler = R18ImportHandler(R18Config(), web_client, tmp_path)
        result = await handler.handle(R18ImportPayload())
        assert result.success is False
        assert result.error is not None

    @pytest.mark.asyncio(loop_scope="function")
    @pytest.mark.parametrize("download_url", [None, ""])
    async def test_empty_download_url_skips_with_success(
        self, tmp_path, web_client, monkeypatch, download_url, ensured
    ):
        """未配置下载地址 = 不自动导入: 定时任务成功跳过, 不碰 importer 与状态文件."""
        cfg = R18Config(dsn="postgresql://u@h/postgres", download_url=download_url)
        handler = R18ImportHandler(cfg, web_client, tmp_path)

        async def _run(self, current_meta=None):
            raise AssertionError("importer must not run")

        monkeypatch.setattr("amane.handlers.r18_import.R18Importer.run", _run)
        result = await handler.handle(R18ImportPayload())

        assert result.success is True
        assert result.result is not None
        assert result.result.imported is False
        assert not (tmp_path / "r18_import.json").exists()
        assert len(ensured) == 1  # 不下载也补建缺的索引

    @pytest.mark.asyncio(loop_scope="function")
    async def test_successful_import_persists_etag(self, tmp_path, web_client, monkeypatch, ensured):
        cfg = R18Config(dsn="postgresql://u@h/postgres", download_url="https://x/dump.sql.gz")
        handler = R18ImportHandler(cfg, web_client, tmp_path)

        async def _run(self, current_meta=None):
            return True, "", _meta("new-etag")

        monkeypatch.setattr("amane.handlers.r18_import.R18Importer.run", _run)
        result = await handler.handle(R18ImportPayload())

        assert result.success is True
        assert result.result is not None
        assert result.result.imported is True
        assert result.result.etag == "new-etag"
        assert ensured == []  # 真导入时导入过程自己建
        # 状态落盘
        state = json.loads(read_text(tmp_path / "r18_import.json"))
        assert state["etag"] == "new-etag"

    @pytest.mark.asyncio(loop_scope="function")
    async def test_loads_prior_meta_for_comparison(self, tmp_path, web_client, monkeypatch, ensured):
        cfg = R18Config(dsn="postgresql://u@h/postgres", download_url="https://x/dump.sql.gz")
        # 预置上次导入的状态
        write_text(tmp_path / "r18_import.json", json.dumps(_meta("old")._asdict()))
        handler = R18ImportHandler(cfg, web_client, tmp_path)

        seen: dict = {}

        async def _run(self, current_meta=None):
            seen["current"] = current_meta
            return True, "", _meta("old")  # 远程未变

        monkeypatch.setattr("amane.handlers.r18_import.R18Importer.run", _run)
        result = await handler.handle(R18ImportPayload())

        # handler 应把已存状态传给 importer 作比对基准
        assert seen["current"] is not None
        assert seen["current"].etag == "old"
        assert result.success is True
        assert result.result is not None
        assert result.result.imported is False  # 未变化, 视为跳过
        assert len(ensured) == 1

    @pytest.mark.asyncio(loop_scope="function")
    async def test_force_ignores_prior_meta(self, tmp_path, web_client, monkeypatch):
        cfg = R18Config(dsn="postgresql://u@h/postgres", download_url="https://x/dump.sql.gz")
        write_text(tmp_path / "r18_import.json", json.dumps(_meta("old")._asdict()))
        handler = R18ImportHandler(cfg, web_client, tmp_path)

        seen: dict = {}

        async def _run(self, current_meta=None):
            seen["current"] = current_meta
            return True, "", _meta("forced")

        monkeypatch.setattr("amane.handlers.r18_import.R18Importer.run", _run)
        result = await handler.handle(R18ImportPayload(force=True))

        assert seen["current"] is None  # force → 不传比对基准
        assert result.success is True

    @pytest.mark.asyncio(loop_scope="function")
    async def test_import_failure_propagates_error(self, tmp_path, web_client, monkeypatch):
        cfg = R18Config(dsn="postgresql://u@h/postgres", download_url="https://x/dump.sql.gz")
        handler = R18ImportHandler(cfg, web_client, tmp_path)

        async def _run(self, current_meta=None):
            return False, "schema 校验失败", None

        monkeypatch.setattr("amane.handlers.r18_import.R18Importer.run", _run)
        result = await handler.handle(R18ImportPayload())

        assert result.success is False
        assert result.error == "schema 校验失败"
        # 失败不写状态
        assert not (tmp_path / "r18_import.json").exists()
