"""(fork) mihomo 程序本身: 固定版本与官方校验值. 首次使用时下载, 更新与退回由「依赖项」页管理.

固定版本是实测过的: 配置写法随版本变, 更新的版本要先试连一次线路才换上 (``dependencies/items/mihomo.py``).
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from ..dependencies.fetch import WebFetch
from ..dependencies.programs import Asset, GithubProgram, ProgramError, ensure_program
from .mihomo_line import LineError

if TYPE_CHECKING:
    from pathlib import Path

    from ..dependencies.fetch import Fetch

MIHOMO = GithubProgram(
    name="mihomo",
    repo="MetaCubeX/mihomo",
    version="1.19.35",
    # x86_64 一律用 compatible: 普通版在旧 CPU 上起不来.
    assets={
        ("win32", "x86_64"): Asset(
            "mihomo-windows-amd64-compatible-v{version}.zip",
            "ef7dd4dfd66a3c0f89325b6a69a946ca0962f5419c2e35df70d64647cde5dc6a",
        ),
        ("win32", "aarch64"): Asset(
            "mihomo-windows-arm64-v{version}.zip",
            "1c97ca17a867bad9a5052cb3a3e2773c7ae6da814acb662c6047549ed7c243d2",
        ),
        ("linux", "x86_64"): Asset(
            "mihomo-linux-amd64-compatible-v{version}.gz",
            "798912cbd19709af3851cfa774870c60750f6475d78dbf3379b56c68cd81ed6f",
        ),
        ("linux", "aarch64"): Asset(
            "mihomo-linux-arm64-v{version}.gz",
            "c905e5b269be631c0b0335ea23e26693d168f01ffc6bedcd818f6e7fa86fcf94",
        ),
        ("darwin", "x86_64"): Asset(
            "mihomo-darwin-amd64-compatible-v{version}.gz",
            "59d6ff6d2e9d38ea5716e430edb400c3492eafb4e9e3eda6b3d933dd5f6f6147",
        ),
        ("darwin", "aarch64"): Asset(
            "mihomo-darwin-arm64-v{version}.gz",
            "82964a173f0c8741e22cf361dd9b78da1e8840c02ec0a1af6b5aa849a684aed7",
        ),
    },
)


async def ensure_mihomo(data_dir: Path, proxy: str | None = None, *, fetch: Fetch | None = None) -> Path:
    """程序的位置; 还没有就下载. 下载不到或内容不对抛 ``LineError``."""
    try:
        return await ensure_program(MIHOMO, data_dir, fetch or WebFetch(lambda: proxy))
    except ProgramError as exc:
        raise LineError(str(exc)) from None
