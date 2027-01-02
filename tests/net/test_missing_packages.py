"""启动时检查可选依赖 (Q156): 设置里要用浏览器引擎而包没装 -> 告警; 都在 -> 不告警; 任何情况下都不阻止启动."""

from __future__ import annotations

import dataclasses
import importlib.util

import pytest
from structlog.testing import capture_logs

from amane.app.alerts import AlertBoard, refresh_dependency_alerts
from amane.config import HotSettings
from amane.crawlers.actor.registry import actor_registry
from amane.crawlers.actor.sites.xslist import XsListActorCrawler
from amane.crawlers.base import CrawlerProfile
from amane.enums import BrowserBackendName, BrowserMode
from amane.net.backends import BROWSER_EXTRA_FIX, configured_engine_backends, missing_browser_packages

_REAL_FIND_SPEC = importlib.util.find_spec


def _hot(monkeypatch: pytest.MonkeyPatch, **site_overrides: dict) -> HotSettings:
    """设置校验会拒绝当前环境没装的引擎, 所以先假装都装了再构造."""
    _patch_find_spec(monkeypatch, set())
    monkeypatch.setattr("amane.config.manager._require_browser_engine", lambda backend, **_: backend)
    return HotSettings.model_validate({"scraping": {"site_config": site_overrides}})


def _patch_find_spec(monkeypatch: pytest.MonkeyPatch, absent: set[str]) -> None:
    def fake(name: str, package: str | None = None):
        return None if name in absent else _REAL_FIND_SPEC("os")  # 任意一个真实 spec

    monkeypatch.setattr(importlib.util, "find_spec", fake)


def test_warns_when_configured_engine_package_is_missing(monkeypatch: pytest.MonkeyPatch) -> None:
    hot = _hot(
        monkeypatch, javlibrary={"browser_backend": [BrowserBackendName.CAMOUFOX, BrowserBackendName.PATCHRIGHT]}
    )
    _patch_find_spec(monkeypatch, {"camoufox"})
    board = AlertBoard()
    with capture_logs() as logs:
        missing = refresh_dependency_alerts(hot, board)
    assert missing == ["camoufox"]
    warnings = [e for e in logs if e["log_level"] == "warning"]
    assert len(warnings) == 1 and warnings[0]["package"] == "camoufox" and warnings[0]["fix"] == BROWSER_EXTRA_FIX
    assert "uv sync --all-extras" in BROWSER_EXTRA_FIX and "just sync" in BROWSER_EXTRA_FIX
    [alert] = board.items()
    assert (alert.code, alert.severity, alert.params["package"]) == ("missing_dependency", "warning", "camoufox")


def test_no_warning_when_packages_present(monkeypatch: pytest.MonkeyPatch) -> None:
    hot = _hot(
        monkeypatch, javlibrary={"browser_backend": [BrowserBackendName.CAMOUFOX], "use_browser": BrowserMode.ALWAYS}
    )
    board = AlertBoard()
    with capture_logs() as logs:
        assert refresh_dependency_alerts(hot, board) == []
    assert not [e for e in logs if e["log_level"] == "warning"] and board.items() == []


def test_alert_cleared_once_package_is_back_and_not_repeated(monkeypatch: pytest.MonkeyPatch) -> None:
    hot = _hot(monkeypatch, javlibrary={"browser_backend": [BrowserBackendName.PATCHRIGHT]})
    board = AlertBoard()
    _patch_find_spec(monkeypatch, {"patchright"})
    with capture_logs() as first:
        refresh_dependency_alerts(hot, board)
    with capture_logs() as again:
        refresh_dependency_alerts(hot, board)  # 热重载再查一次: 不重复刷日志
    assert len([e for e in first if e["log_level"] == "warning"]) == 1
    assert not [e for e in again if e["log_level"] == "warning"] and len(board.items()) == 1
    _patch_find_spec(monkeypatch, set())
    refresh_dependency_alerts(hot, board)
    assert board.items() == []


def test_default_settings_only_need_engines_for_sites_that_must_render() -> None:
    """默认设置里只有声明了 ``needs_browser`` 的 javlibrary / surugaya / javten 要用本机引擎, 走默认顺序; xslist 只走过盾服务, 其余 auto 的站不算「用到」."""
    assert configured_engine_backends(HotSettings()) == {BrowserBackendName.PATCHRIGHT, BrowserBackendName.CAMOUFOX}
    all_off = {str(s): {"use_browser": BrowserMode.OFF} for s in HotSettings().scraping.site_config}
    assert configured_engine_backends(HotSettings.model_validate({"scraping": {"site_config": all_off}})) == frozenset()


def test_global_backend_list_and_always_mode_count(monkeypatch: pytest.MonkeyPatch) -> None:
    solver_only = HotSettings.model_validate({"network": {"browser": {"backend": ["solver"]}}})
    assert configured_engine_backends(solver_only) == frozenset()  # 全局列表压过各站
    off = _hot(
        monkeypatch,
        javlibrary={"use_browser": BrowserMode.OFF, "browser_backend": [BrowserBackendName.CAMOUFOX]},
        xslist={"use_browser": BrowserMode.OFF},
        javten={"use_browser": BrowserMode.OFF},
        surugaya={"use_browser": BrowserMode.OFF},
    )
    assert BrowserBackendName.CAMOUFOX not in configured_engine_backends(off)
    explicit = _hot(monkeypatch, javbus={"browser_backend": [BrowserBackendName.CAMOUFOX]})
    assert BrowserBackendName.CAMOUFOX in configured_engine_backends(explicit)


@pytest.mark.asyncio
async def test_startup_does_not_block_when_packages_missing(monkeypatch: pytest.MonkeyPatch) -> None:
    """``missing_browser_packages`` 只返回清单, 不抛异常; 配置了也缺包时应用照常起得来 (告警栏里能看到)."""
    hot = _hot(monkeypatch, javlibrary={"use_browser": BrowserMode.ALWAYS})
    _patch_find_spec(monkeypatch, {"camoufox", "patchright"})
    assert missing_browser_packages(hot) == ["camoufox", "patchright"]


def _only(site: str, **config: object) -> HotSettings:
    """除 ``site`` 外全部站点关掉浏览器."""
    sites: dict[str, dict] = {str(s): {"use_browser": BrowserMode.OFF} for s in HotSettings().scraping.site_config}
    sites[site] = {"use_browser": BrowserMode.AUTO, **config}
    return HotSettings.model_validate({"scraping": {"site_config": sites}})


def test_solver_only_source_needs_no_local_engine(monkeypatch: pytest.MonkeyPatch) -> None:
    """只走过盾服务的来源: 默认设置、后端列表留空或全局列表含本机引擎, 都不算要用引擎. (xslist 改声明来测)"""
    gated = dataclasses.replace(XsListActorCrawler.profile(), solver_only=True)
    monkeypatch.setattr(XsListActorCrawler, "profile", classmethod(lambda cls: gated))
    assert configured_engine_backends(_only("xslist", browser_backend=[BrowserBackendName.SOLVER])) == frozenset()
    assert configured_engine_backends(_only("xslist", browser_backend=[])) == frozenset()
    hot = HotSettings.model_validate({"network": {"browser": {"backend": ["solver", "patchright"]}}})
    only = _only("xslist")
    only.network = hot.network
    assert configured_engine_backends(only) == frozenset()


def test_actor_only_source_with_needs_browser_counts(monkeypatch: pytest.MonkeyPatch) -> None:
    """只注册在演员来源里的站声明了 ``needs_browser`` (且不限 solver), 同样算要用引擎."""

    class _ActorOnly:
        @classmethod
        def profile(cls) -> CrawlerProfile:
            return CrawlerProfile(name="xslist", base_url="https://actor.test", needs_browser=True)

    monkeypatch.setitem(actor_registry._classes, "xslist", _ActorOnly)
    hot = _only("xslist", browser_backend=[])
    assert configured_engine_backends(hot) == {BrowserBackendName.PATCHRIGHT, BrowserBackendName.CAMOUFOX}
