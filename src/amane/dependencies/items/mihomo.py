"""(fork) mihomo: 115 专用线路与 Surfshark 节点共用."""

from __future__ import annotations

import asyncio
from typing import TYPE_CHECKING

from ...net.mihomo_line import OUTPUT_LOG, LineError, mihomo_line
from ...net.mihomo_program import MIHOMO
from ...net.surfshark_city import surfshark_city
from ..base import DependencyError, TrialError
from .managed import ManagedProgram, ask_version

if TYPE_CHECKING:
    from pathlib import Path

    from ...cloud115.connection import ConnectionHub
    from ...net.surfshark import NodeCatalog
    from ..base import Context, Report

_PROBE_URL = "https://www.cloudflare.com/cdn-cgi/trace"


class Mihomo(ManagedProgram):
    name = MIHOMO.name
    program = MIHOMO

    def __init__(self, context: Context, hub: ConnectionHub, catalog: NodeCatalog) -> None:
        super().__init__(context)
        self._hub = hub
        self._catalog = catalog

    def wanted(self) -> bool:
        return bool(self.hot.cloud115.repack_line_city) or self.hot.network.surfshark.enabled

    async def trial(self, path: Path, report: Report) -> None:
        """能运行, 再连一次 115 线路的城市. 没填私钥或没选城市时只核对能运行."""
        try:
            await ask_version(path, "-v")
        except DependencyError as exc:
            raise TrialError(f"新版{exc}") from None
        city = self.hot.cloud115.repack_line_city
        if not city or not self.hot.network.surfshark.private_key:
            report.step("没有选专用线路的城市或没填 Surfshark 私钥, 只确认了能运行")
            return
        report.step("让 115 的传输先停一下, 用新版连一次专用线路")
        async with self._hub.quiet():  # 同一个节点同时只能连一条; 结束后传输自动接着做, 改用当时选用的版本
            problem = await self._connect(path)
            if problem is None:
                return
            updated = await asyncio.to_thread(MIHOMO.updated_path, self.context.data_dir)
            now = updated or MIHOMO.path(self.context.data_dir, MIHOMO.version)
            if now.is_file() and await self._connect(now) is not None:
                raise DependencyError(f"现在的版本也连不上专用线路, 先不更新: {problem}")
        raise TrialError(f"新版连不上专用线路: {problem}")

    async def _connect(self, program: Path) -> str | None:
        """返回哪里不对, 连上了为空."""
        hot = self.hot
        try:
            node = await surfshark_city(hot.cloud115.repack_line_city, hot.network.surfshark, self._catalog)
            async with mihomo_line(program, node, self.context.data_dir / "cloud115" / "line-trial", _PROBE_URL):
                return None
        except LineError as exc:
            return str(exc)

    def output(self) -> Path | None:
        """两处线路里最近写过的那一份."""
        data_dir = self.context.data_dir
        logs = [data_dir / place / OUTPUT_LOG for place in ("cloud115/line", "surfshark/run")]
        found = [log for log in logs if log.is_file()]
        return max(found, key=lambda log: log.stat().st_mtime, default=None)
