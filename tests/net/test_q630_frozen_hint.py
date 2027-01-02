"""(fork) Q630: 打包版补装不了浏览器引擎包, 依赖项页、告警与日志不给 ``uv`` 命令."""

from __future__ import annotations

import json
import sys
from importlib.metadata import PackageNotFoundError
from pathlib import Path
from typing import cast

import pytest

from amane.app.alerts import AlertBoard, refresh_dependency_alerts
from amane.config import HotSettings
from amane.dependencies.base import DependencyState
from amane.dependencies.items import bundled
from amane.enums import BrowserBackendName

_LOCALES = Path(__file__).parents[2] / "web" / "src" / "i18n" / "locales"


def _not_installed(_name: str) -> str:
    raise PackageNotFoundError(_name)


def _missing(monkeypatch: pytest.MonkeyPatch, *, frozen: bool) -> None:
    monkeypatch.setattr(sys, "frozen", frozen, raising=False)
    monkeypatch.setattr(bundled, "version", _not_installed)
    monkeypatch.setattr(bundled, "module_available", lambda _module: False, raising=False)


@pytest.mark.parametrize(("frozen", "command"), [(True, False), (False, True)])
@pytest.mark.asyncio
async def test_q630_dependency_page_hint(monkeypatch: pytest.MonkeyPatch, frozen: bool, command: bool) -> None:
    _missing(monkeypatch, frozen=frozen)
    item = bundled.BrowserEngine(cast("bundled.Context", object()), BrowserBackendName.CAMOUFOX)

    probe = await item.probe()

    assert probe.state is DependencyState.MISSING
    assert probe.detail is not None and ("uv " in probe.detail) is command
    assert ("打包版" in probe.detail) is not command


@pytest.mark.asyncio
async def test_q630_packaged_engine_without_metadata_is_ready(monkeypatch: pytest.MonkeyPatch) -> None:
    """打包版带了模块但没带分发元数据: 不能报「没有安装」."""
    _missing(monkeypatch, frozen=True)
    monkeypatch.setattr(bundled, "module_available", lambda _module: True, raising=False)
    item = bundled.BrowserEngine(cast("bundled.Context", object()), BrowserBackendName.CAMOUFOX)

    assert (await item.probe()).state is DependencyState.READY


def test_q630_alert_has_no_command_when_packaged(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(sys, "frozen", True, raising=False)
    monkeypatch.setattr("amane.app.alerts.missing_browser_packages", lambda _hot: ["camoufox"])
    board = AlertBoard()

    refresh_dependency_alerts(cast("HotSettings", object()), board)

    [alert] = board.items()
    assert "uv " not in alert.params["fix"]


@pytest.mark.parametrize("language", ["zh-CN", "en"])
def test_q630_alert_text_leaves_the_command_to_the_backend(language: str) -> None:
    text = (_LOCALES / language / "common.json").read_text(encoding="utf-8")
    body = next(line for line in text.splitlines() if "{{package}}" in line and "{{fix}}" in line)
    assert "uv sync" not in body
    json.loads(text)
