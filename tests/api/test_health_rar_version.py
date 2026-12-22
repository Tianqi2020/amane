"""(fork) 解 115 上拿回来的包要 rar 7.12 及以上 (更早版本有目录穿越漏洞): 版本低时健康检查提示."""

from __future__ import annotations

from typing import TYPE_CHECKING

import pytest
import pytest_asyncio
from httpx2 import ASGITransport, AsyncClient

from amane.api.routes import API_PREFIX
from amane.config import HotSettings
from amane.library.rar import version_warning
from tests.api.conftest import make_app

if TYPE_CHECKING:
    from collections.abc import AsyncGenerator
    from pathlib import Path

TOKEN = "FAKE-health-token"


@pytest.mark.parametrize(
    ("banner", "warns"),
    [
        ("\nRAR 7.11 x64   Copyright (c)", True),
        ("RAR 6.24 x64", True),
        ("RAR 7.12 x64", False),
        ("RAR 8.0", False),
    ],
)
def test_version_warning(banner: str, warns: bool) -> None:
    assert (version_warning(banner) is not None) is warns


@pytest.mark.asyncio(loop_scope="function")
async def test_health_reports_an_old_rar(client: AsyncClient, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("amane.api.routes.health.rar_warnings", lambda _config: ["rar 版本过旧"])

    body = (await client.get("health")).json()

    assert body["status"] == "ok" and body["warnings"] == ["rar 版本过旧"]


@pytest_asyncio.fixture
async def token_client(tmp_path: Path) -> AsyncGenerator[AsyncClient]:
    app = make_app(HotSettings(), tmp_path / "data", tmp_path / "logs", tmp_path / "files", token=TOKEN)
    async with (
        app.router.lifespan_context(app),
        AsyncClient(transport=ASGITransport(app=app), base_url=f"http://test{API_PREFIX}/") as client,
    ):
        yield client


@pytest.mark.asyncio(loop_scope="function")
async def test_health_keeps_the_rar_version_from_anonymous_callers(
    token_client: AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """健康检查免登录: 没带凭据的只知道活着, 不知道本机 rar 是哪个有漏洞的版本."""
    monkeypatch.setattr("amane.api.routes.health.rar_warnings", lambda _config: ["rar 版本过旧"])

    for headers in ({}, {"Authorization": "Bearer wrong"}, {"Cookie": "amane_token=wrong"}):
        anonymous = await token_client.get("health", headers=headers)
        assert anonymous.status_code == 200 and anonymous.json()["status"] == "ok"
        assert anonymous.json()["warnings"] == []
    for headers in ({"Authorization": f"Bearer {TOKEN}"}, {"Cookie": f"amane_token={TOKEN}"}):
        assert (await token_client.get("health", headers=headers)).json()["warnings"] == ["rar 版本过旧"]
