"""浏览器后端可用性探测: 分发是否带本地引擎, bsk 是否装好并连上浏览器, solver 是否在应答.

只回答「这个实例能不能用这个后端」, 不代表某个来源可达 —— 那是 ``/network/check`` 的职责.
"""

from __future__ import annotations

import importlib.util
import sys
from dataclasses import dataclass
from typing import TYPE_CHECKING
from urllib.parse import urlsplit  # (fork)

import httpx2
import structlog

from ..enums import BrowserBackendName, BrowserMode
from ..secret_scrub import redact_text, redact_url
from .bsk import probe_bsk

# (fork)
if TYPE_CHECKING:
    from ..config import HotSettings

logger = structlog.get_logger()

# solver 只做协议握手, 不渲染页面: 起浏览器要几十秒, 且真实抓取已有来源连通性检查.
_SOLVER_PROBE_TIMEOUT_S = 1.5
# 本地引擎的模块名; 缺失即当前分发不含该引擎, 与 ``config.manager._require_browser_engine`` 同源.
# (fork)
MODULE_BACKENDS: dict[BrowserBackendName, str] = {
    BrowserBackendName.PATCHRIGHT: "patchright",
    BrowserBackendName.CAMOUFOX: "camoufox",
}


@dataclass(frozen=True)
class ConnectedBrowser:
    """bsk 已连接的浏览器实例."""

    instance_id: str
    name: str
    extension_version: str | None
    unresponsive: bool


@dataclass(frozen=True)
class BackendProbe:
    """一个后端的可用性; ``detail`` 供界面原样展示."""

    backend: BrowserBackendName
    available: bool
    detail: str | None = None
    version: str | None = None
    browsers: tuple[ConnectedBrowser, ...] = ()


def module_available(module: str) -> bool:
    """只查模块是否可被找到, 不执行导入: 探测端点不应有 import 副作用."""
    try:
        return importlib.util.find_spec(module) is not None
    except ImportError, ValueError:
        return False


def _module_probe(backend: BrowserBackendName, module: str) -> BackendProbe:
    if module_available(module):
        return BackendProbe(backend=backend, available=True, detail=f"已包含 {module}")
    return BackendProbe(backend=backend, available=False, detail=f"当前分发未包含 {module}")


async def probe_solver(
    url: str,
    *,
    timeout_s: float = _SOLVER_PROBE_TIMEOUT_S,
    transport: httpx2.AsyncBaseTransport | None = None,
) -> BackendProbe:
    # (fork)
    """对 ``/v1`` 发一次 ``sessions.list``: 确认对端是 FlareSolverr 兼容服务.

    只做端口探测会把「别的服务占了这个端口」误判为可用; 真渲染一次又要起浏览器,
    代价和语义都不适合放在环境自检里. ``transport`` 仅测试注入用.

    不支持会话命令的兼容服务 (如 trawl 1.x) 会回一个 ``status: error`` 的 FlareSolverr 信封 (常带 4xx): (fork)
    信封形状本身足以确认协议, 判为可用; 后端随后改用不带会话的请求.
    """
    endpoint = f"{url.rstrip('/')}/v1"
    try:
        async with httpx2.AsyncClient(timeout=timeout_s, transport=transport, trust_env=False) as client:
            response = await client.post(endpoint, json={"cmd": "sessions.list"})
    except Exception as exc:
        return BackendProbe(
            # (fork)
            backend=BrowserBackendName.SOLVER,
            available=False,
            detail=redact_text(f"无法连接 solver: {type(exc).__name__}: {exc}"),
        )
    try:
        payload = response.json()
    except ValueError:
        # (fork)
        payload = None
    if response.status_code >= 400 and not _is_envelope(payload):
        return BackendProbe(
            backend=BrowserBackendName.SOLVER, available=False, detail=f"solver 返回 HTTP {response.status_code}"
        )
    if payload is None:
        return BackendProbe(backend=BrowserBackendName.SOLVER, available=False, detail="solver 应答不是 JSON")
    if not isinstance(payload, dict):
        return BackendProbe(backend=BrowserBackendName.SOLVER, available=False, detail="solver 应答不是对象")
    # (fork)
    if payload.get("status") != "ok" and _is_envelope(payload):
        return BackendProbe(
            backend=BrowserBackendName.SOLVER,
            available=True,
            detail=f"{redact_url(endpoint)} (不支持会话, 按无会话方式请求)",
        )
    if payload.get("status") != "ok":
        message = payload.get("message")
        # (fork)
        detail = redact_text(message) if isinstance(message, str) and message else "solver 应答不是 ok"
        return BackendProbe(backend=BrowserBackendName.SOLVER, available=False, detail=detail)
    # (fork)
    return BackendProbe(backend=BrowserBackendName.SOLVER, available=True, detail=redact_url(endpoint))


def _is_envelope(payload: object) -> bool:
    """FlareSolverr 应答信封: ``status`` 为 ok / error 且带协议版本号."""
    return (
        isinstance(payload, dict)
        and payload.get("status") in ("ok", "error")
        and isinstance(payload.get("version"), str)
    )


async def probe_backends(*, solver_url: str, bsk_path: str | None = None) -> tuple[BackendProbe, ...]:
    """按固定顺序探测全部后端; ``off`` 不是可缺的后端, 不出现在结果里."""
    # (fork)
    probes = [_module_probe(backend, module) for backend, module in MODULE_BACKENDS.items()]
    status = await probe_bsk(bsk_path)
    probes.append(
        BackendProbe(
            backend=BrowserBackendName.BSK,
            available=status.available,
            detail=status.detail,
            version=status.daemon_version,
            browsers=tuple(
                ConnectedBrowser(
                    instance_id=browser.instance_id,
                    name=browser.name,
                    extension_version=browser.extension_version,
                    unresponsive=browser.unresponsive,
                )
                for browser in status.browsers
            ),
        )
    )
    probes.append(await probe_solver(solver_url))
    return tuple(probes)


BROWSER_EXTRA_FIX = "uv sync --all-extras (或 just sync; 不带参数的 uv sync 会把 browser extra 删掉)"
"""缺本地浏览器引擎时的修复命令 (源码运行)."""
PACKAGED_EXTRA_FIX = "打包版不带这个组件, 不能补装; 请在设置里改用过盾服务 (solver) 或已连接的浏览器 (bsk)"
"""(fork, Q630) 打包版里没有命令可跑."""


def is_packaged() -> bool:
    """(fork) 是不是打包版 (PyInstaller 设 ``sys.frozen``)."""
    return bool(getattr(sys, "frozen", False))


def browser_extra_fix() -> str:
    """(fork, Q630) 缺本地浏览器引擎时给用户的说法."""
    return PACKAGED_EXTRA_FIX if is_packaged() else BROWSER_EXTRA_FIX


def configured_engine_backends(hot: HotSettings) -> frozenset[BrowserBackendName]:
    """设置里要用到的本地浏览器引擎 (patchright / camoufox).

    各站 ``use_browser`` 不是 ``off`` 时: 全局 ``network.browser.backend`` 非空用它 (压过各站), 否则用该站 ``browser_backend``;
    两者都空时, 只有「一定要用浏览器过盾」的站 (``use_browser=always``, 或来源声明了 ``needs_browser``, 如 javlibrary)
    才走默认顺序 (含两个引擎); 其余站 ``auto`` 且没指定后端的, 只在遇到挑战时才可能用到, 不算.
    (fork) 声明 ``solver_only`` 的来源不计任何本机引擎.
    """
    # 函数内导入: 爬虫注册表与各爬虫依赖 net 层, 顶层导入会成环
    from ..crawlers import registry  # noqa: PLC0415  # 成环: crawlers 依赖回本模块
    from ..crawlers.actor.registry import actor_registry  # noqa: PLC0415  # 成环: crawlers 依赖回本模块
    from .browser import DEFAULT_BACKEND_ORDER  # noqa: PLC0415  # 成环: net.browser 依赖回本模块

    wanted: set[BrowserBackendName] = set()
    global_chain = [b for b in hot.network.browser.backend if b is not BrowserBackendName.OFF]
    for site, cfg in hot.scraping.site_config.items():
        if cfg.use_browser is BrowserMode.OFF:
            continue
        crawler_cls = registry.get(str(site)) or actor_registry.get(str(site))  # (fork) 只作演员来源的站
        if crawler_cls is not None and crawler_cls.profile().solver_only:
            continue  # (fork) 只走过盾服务, 全局列表也压不过: 用不到本机引擎
        chain = global_chain or [b for b in cfg.browser_backend if b is not BrowserBackendName.OFF]
        if not chain:
            must_render = cfg.use_browser is BrowserMode.ALWAYS or (
                crawler_cls is not None and crawler_cls.profile().needs_browser
            )
            chain = list(DEFAULT_BACKEND_ORDER) if must_render else []
        wanted.update(chain)
    return frozenset(wanted & MODULE_BACKENDS.keys())


def missing_browser_packages(hot: HotSettings) -> list[str]:
    """设置里要用、但当前环境没装的本地浏览器引擎包名 (``importlib.util.find_spec`` 找不到的)."""
    return sorted(
        module
        for backend, module in MODULE_BACKENDS.items()
        if backend in configured_engine_backends(hot) and not module_available(module)
    )


def persisted_clearance_scopes() -> frozenset[str]:
    """(fork) 声明 ``persist_clearance`` 的来源: 它们过盾拿到的 clearance 跨重启保留 (``net.clearance_store``)."""
    # 函数内导入: 爬虫注册表与各爬虫依赖 net 层, 顶层导入会成环
    from ..crawlers import registry  # noqa: PLC0415  # 成环: crawlers 依赖回本模块
    from ..crawlers.actor.registry import actor_registry  # noqa: PLC0415  # 成环: crawlers 依赖回本模块

    classes = [*(registry.get(site) for site in registry.sites()), *actor_registry.classes()]
    return frozenset(str(cls.profile().name) for cls in classes if cls is not None and cls.profile().persist_clearance)


def clearance_download_sites() -> dict[str, tuple[str, str]]:
    """(fork) 声明 ``clearance_downloads`` 的来源: 主机 -> (来源, 过盾页)."""
    # 函数内导入: 爬虫注册表与各爬虫依赖 net 层, 顶层导入会成环
    from ..crawlers import registry  # noqa: PLC0415  # 成环: crawlers 依赖回本模块
    from ..crawlers.actor.registry import actor_registry  # noqa: PLC0415  # 成环: crawlers 依赖回本模块

    classes = [*(registry.get(site) for site in registry.sites()), *actor_registry.classes()]
    profiles = (cls.profile() for cls in classes if cls is not None)
    return {
        host: (str(profile.name), profile.solver_warmup_url or profile.base_url)
        for profile in profiles
        if profile.clearance_downloads and (host := urlsplit(profile.base_url).hostname)
    }


def loopback_proxy_skip_scopes() -> frozenset[str]:
    """(fork) 声明 ``solver_skips_loopback_proxy`` 的来源."""
    # 函数内导入: 爬虫注册表与各爬虫依赖 net 层, 顶层导入会成环
    from ..crawlers import registry  # noqa: PLC0415  # 成环: crawlers 依赖回本模块

    classes = [registry.get(site) for site in registry.sites()]
    return frozenset(
        str(cls.profile().name) for cls in classes if cls is not None and cls.profile().solver_skips_loopback_proxy
    )


def fresh_session_scopes() -> frozenset[str]:
    """(fork) 声明 ``solver_fresh_session`` 的来源: solver 取页失败后换新名字的会话, 隔一会儿才重试."""
    # 函数内导入: 爬虫注册表与各爬虫依赖 net 层, 顶层导入会成环
    from ..crawlers import registry  # noqa: PLC0415  # 成环: crawlers 依赖回本模块
    from ..crawlers.actor.registry import actor_registry  # noqa: PLC0415  # 成环: crawlers 依赖回本模块

    classes = [*(registry.get(site) for site in registry.sites()), *actor_registry.classes()]
    return frozenset(
        str(cls.profile().name) for cls in classes if cls is not None and cls.profile().solver_fresh_session
    )


def solver_only_sources() -> frozenset[str]:
    """(fork) 声明 ``solver_only`` 的来源: 过验证只走过盾服务."""
    # 函数内导入: 爬虫注册表与各爬虫依赖 net 层, 顶层导入会成环
    from ..crawlers import registry  # noqa: PLC0415  # 成环: crawlers 依赖回本模块
    from ..crawlers.actor.registry import actor_registry  # noqa: PLC0415  # 成环: crawlers 依赖回本模块

    classes = [*(registry.get(site) for site in registry.sites()), *actor_registry.classes()]
    return frozenset(str(cls.profile().name) for cls in classes if cls is not None and cls.profile().solver_only)


def solver_warmup_urls() -> dict[str, str]:
    """(fork) 声明 ``solver_warmup_url`` 的来源 -> 先送 solver 过盾的那一页."""
    # 函数内导入: 爬虫注册表与各爬虫依赖 net 层, 顶层导入会成环
    from ..crawlers import registry  # noqa: PLC0415  # 成环: crawlers 依赖回本模块
    from ..crawlers.actor.registry import actor_registry  # noqa: PLC0415  # 成环: crawlers 依赖回本模块

    classes = [*(registry.get(site) for site in registry.sites()), *actor_registry.classes()]
    profiles = (cls.profile() for cls in classes if cls is not None)
    return {str(profile.name): profile.solver_warmup_url for profile in profiles if profile.solver_warmup_url}
