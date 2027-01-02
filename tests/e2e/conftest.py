"""(fork) 全流程验收 (下载 → 刮削 → 待处理 → 整理 → 落盘预演 → 弃置 → 撤销) 的进程内夹具.

进程内的真应用 + 真 worker + 真 SQLite + ``tmp_path`` 下的假小片库; 站点全部换成假响应, 网络请求一律失败 (见 ``world.py``).
``@pytest.mark.parametrize("app", [True], indirect=True)`` = 开测试模式 (整理的撤销走「全部还原」, D-02).
"""

from typing import TYPE_CHECKING

import pytest
import pytest_asyncio

from amane.config import DiscardConfig, HotSettings, TestModeConfig
from tests.api.conftest import (  # noqa: F401  复用 API 测试的夹具 (含自动生效的几个)
    _inline_preview_stays_synchronous,
    _javdb_always_requested,
    _no_prescrape,
    _no_real_browser,
    client,
    make_app,
    repo,
)
from tests.e2e.world import World

if TYPE_CHECKING:
    from pathlib import Path

    from fastapi import FastAPI
    from httpx2 import AsyncClient

    from amane.db.repository import Repository


@pytest.fixture
def app(request: pytest.FixtureRequest, tmp_path: Path, fake_rar: str) -> FastAPI:
    files = tmp_path / "files"
    hot = HotSettings(
        test_mode=TestModeConfig(enabled=bool(getattr(request, "param", False))),
        discard=DiscardConfig(rar_path=fake_rar, archive_root=str(files / "upload")),
    )
    (files / "upload").mkdir(parents=True, exist_ok=True)
    return make_app(hot, tmp_path / "data", tmp_path / "logs", files)


@pytest_asyncio.fixture
async def world(
    client: AsyncClient,  # noqa: F811
    app: FastAPI,
    repo: Repository,  # noqa: F811
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> World:
    built = World(client, app, repo, tmp_path)
    await built.build(monkeypatch)
    return built
