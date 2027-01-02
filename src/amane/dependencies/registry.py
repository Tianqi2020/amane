"""(fork) 依赖项登记表. 「依赖项」页按这里的顺序显示; 名称与说明的文案在 ``web/src/i18n/locales/*/dependencies.json``."""

from __future__ import annotations

from typing import TYPE_CHECKING

from ..enums import BrowserBackendName
from ..net import camoufox_program
from .base import Context
from .fetch import WebFetch
from .items.bundled import BrowserEngine, SemanticModel
from .items.camoufox import CamoufoxBrowser
from .items.ffmpeg import Ffmpeg
from .items.installed import BrowserSkill, ClaudeCli, Psql, Solver, WinRar
from .items.mihomo import Mihomo
from .items.ollama import Ollama
from .items.upscaler import Upscaler
from .journal import Journal
from .records import RecordBook
from .service import DependencyService

if TYPE_CHECKING:
    from collections.abc import Callable
    from pathlib import Path

    from ..cloud115.connection import ConnectionHub
    from ..config import HotSettings
    from ..llm.local_service import LocalServiceManager
    from ..net.surfshark import NodeCatalog
    from .base import Dependency


def build_dependencies(
    context: Context,
    *,
    llm_service: LocalServiceManager,
    hub: ConnectionHub,
    catalog: NodeCatalog,
    transcoding: Callable[[], bool] = lambda: False,
) -> tuple[Dependency, ...]:
    return (
        Mihomo(context, hub, catalog),
        Ollama(context, llm_service),
        WinRar(context),
        ClaudeCli(context),
        Ffmpeg(context, transcoding),
        Upscaler(context),
        Solver(context),
        BrowserEngine(context, BrowserBackendName.PATCHRIGHT),
        CamoufoxBrowser(context),  # (fork, Q630)
        BrowserSkill(context),
        SemanticModel(context),
        Psql(context),
    )


def build_dependency_service(
    hot: Callable[[], HotSettings],
    data_dir: Path,
    log_dir: Path,
    *,
    llm_service: LocalServiceManager,
    hub: ConnectionHub,
    catalog: NodeCatalog,
    transcoding: Callable[[], bool],
) -> DependencyService:
    camoufox_program.configure(data_dir)  # (fork, Q630)
    records = RecordBook(data_dir)
    context = Context(hot, data_dir, WebFetch(lambda: hot().network.proxy), records)
    items = build_dependencies(context, llm_service=llm_service, hub=hub, catalog=catalog, transcoding=transcoding)
    return DependencyService(items, hot, records, Journal(log_dir / "dependencies"))
