"""(fork) Q282 验收 (出口段): xslist 头像带过盾记录直连取图, 连着被质询也不停用任何代理出口 (原先停用 jp1 / jp2 一小时)."""

from __future__ import annotations

from typing import TYPE_CHECKING

import pytest

from tests.net.test_clearance_gate import IMAGE, _stack, _Upstream

if TYPE_CHECKING:
    from pathlib import Path


@pytest.mark.asyncio(loop_scope="function")
async def test_q282_challenged_avatar_rests_no_exit(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    upstream = _Upstream(403, 403, 403, 403)
    stack = _stack(monkeypatch, upstream)

    assert not await stack.web_client.download(IMAGE, tmp_path / "a.jpg")

    assert upstream.images and all(call["proxy"] is None for call in upstream.images)
    assert all(not entry["cooling"] for entry in stack.exit_health.snapshot())
