"""r18dev 导入器: 换名前在临时库补建查询索引."""

from unittest.mock import AsyncMock, MagicMock

import pytest

from amane.config import R18Config
from amane.crawlers.r18dev import importer as importer_module
from amane.crawlers.r18dev.importer import R18Importer


class _FakeConn:
    def __init__(self, executed: list[str], fail: bool) -> None:
        self._executed = executed
        self._fail = fail

    async def __aenter__(self) -> _FakeConn:
        return self

    async def __aexit__(self, *_: object) -> None:
        return None

    async def execute(self, statement: object) -> None:
        if self._fail:
            raise RuntimeError("boom")
        self._executed.append(str(statement))


def _fake_engine(executed: list[str], *, fail: bool = False) -> MagicMock:
    engine = MagicMock()
    engine.connect.side_effect = lambda: _FakeConn(executed, fail)
    engine.dispose = AsyncMock()
    return engine


@pytest.mark.asyncio
@pytest.mark.parametrize("fail", [False, True], ids=["ok", "failure_does_not_reject_import"])
async def test_ensure_indexes_creates_upper_dvd_id_index(monkeypatch: pytest.MonkeyPatch, fail: bool) -> None:
    executed: list[str] = []
    engine = _fake_engine(executed, fail=fail)
    monkeypatch.setattr(importer_module, "create_async_engine", lambda *_a, **_k: engine)
    config = R18Config(dsn="postgresql+asyncpg://u:p@localhost/postgres")
    await R18Importer(config, MagicMock())._ensure_indexes("tmp_db")
    engine.dispose.assert_awaited_once()
    if not fail:
        assert executed == [
            "CREATE INDEX IF NOT EXISTS derived_video_upper_dvd_id_idx ON derived_video (upper(dvd_id))"
        ]
