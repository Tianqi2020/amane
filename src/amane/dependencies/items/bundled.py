"""(fork) 随本程序一起更新的: patchright 与语义检索模型 (camoufox 见 ``camoufox.py``)."""

from __future__ import annotations

import asyncio
from importlib.metadata import PackageNotFoundError, version
from typing import TYPE_CHECKING

from ...enums import BrowserBackendName
from ...net.backends import configured_engine_backends
from ...net.camoufox_program import package_fix, packaged
from ...semantic.models import DEFAULT_SPEC, backend_for_platform, model_ready, model_root
from ..base import Dependency, DependencyKind, DependencyState, Probe
from .managed import folder_size

if TYPE_CHECKING:
    from ..base import Context


class BrowserEngine(Dependency):
    kind = DependencyKind.BUNDLED

    def __init__(self, context: Context, backend: BrowserBackendName) -> None:
        super().__init__(context)
        self.name = str(backend)
        self._backend = backend
        self._version: str | None = None  # (fork) 读到后本进程内不再读

    def _left_out(self) -> bool:
        """(fork, Q630) 打包版不带 patchright."""
        return self._backend is BrowserBackendName.PATCHRIGHT and packaged()

    def wanted(self) -> bool:
        return not self._left_out() and self._backend in configured_engine_backends(self.hot)

    async def probe(self) -> Probe:
        if self._left_out():
            return Probe(state=DependencyState.MISSING, detail="打包版不用")
        if self._version is None:
            try:
                # (fork) 读安装目录放到线程里: 磁盘忙时能耗几十秒, 不能占住事件循环
                self._version = await asyncio.to_thread(version, self.name)
            except PackageNotFoundError:
                return Probe(state=DependencyState.MISSING, detail=f"没有安装, 补装: {package_fix()}")
        return Probe(state=DependencyState.READY, version=self._version)


class SemanticModel(Dependency):
    name = "semantic"
    kind = DependencyKind.BUNDLED

    def wanted(self) -> bool:
        return self.hot.semantic.auto_maintain or model_root(self.context.data_dir, DEFAULT_SPEC).is_dir()

    async def probe(self) -> Probe:
        return await asyncio.to_thread(self._probe)

    def _probe(self) -> Probe:
        spec, data_dir = DEFAULT_SPEC, self.context.data_dir
        folder = model_root(data_dir, spec)
        if not model_ready(spec, backend_for_platform(), data_dir):
            return Probe(state=DependencyState.MISSING, version=spec.version, detail="开始建索引时自动下载")
        return Probe(state=DependencyState.READY, version=spec.version, path=str(folder), size=folder_size(folder))
