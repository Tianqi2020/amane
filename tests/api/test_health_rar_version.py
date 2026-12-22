"""(fork) 解 115 上拿回来的包要 rar 7.12 及以上 (更早版本有目录穿越漏洞): 版本低时健康检查提示."""

from __future__ import annotations

from typing import TYPE_CHECKING

import pytest

from amane.library.rar import version_warning

if TYPE_CHECKING:
    from httpx2 import AsyncClient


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
