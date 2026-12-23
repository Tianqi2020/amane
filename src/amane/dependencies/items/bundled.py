"""(fork) 随本程序一起更新的: 两个浏览器引擎与语义检索模型."""

from __future__ import annotations

import asyncio
from importlib.metadata import PackageNotFoundError, version
from typing import TYPE_CHECKING

from ...net.backends import BROWSER_EXTRA_FIX, configured_engine_backends
from ...semantic.models import DEFAULT_SPEC, backend_for_platform, model_ready, model_root
from ..base import Dependency, DependencyKind, DependencyState, Probe
from .managed import folder_size

if TYPE_CHECKING:
    from ...enums import BrowserBackendName
    from ..base import Context


class BrowserEngine(Dependency):
    kind = DependencyKind.BUNDLED

    def __init__(self, context: Context, backend: BrowserBackendName) -> None:
        super().__init__(context)
        self.name = str(backend)
        self._backend = backend

    def wanted(self) -> bool:
        return self._backend in configured_engine_backends(self.hot)

    async def probe(self) -> Probe:
        try:
            return Probe(state=DependencyState.READY, version=version(self.name))
        except PackageNotFoundError:
            return Probe(state=DependencyState.MISSING, detail=f"没有安装, 补装: {BROWSER_EXTRA_FIX}")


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
