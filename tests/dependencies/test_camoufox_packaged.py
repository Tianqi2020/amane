"""(fork, Q630) 打包版带 camoufox 的 Python 包, 浏览器本体按依赖项管.

要守的不变量:

1. 依赖项页 / 连通性检测说「可以用」⇔ 启动浏览器时真的有可执行文件可用;
2. 下载必核校验值; 校验不过或试运行不过, 原来的版本不动, 不留半装;
3. 打包版从不让 camoufox 自己去下载浏览器 (每处启动都经 ``camoufox_program.launch_kwargs``);
4. 打包版的任何补装提示都不叫用户跑 ``uv``;
5. 打包脚本带上 camoufox, 照旧不带 patchright.
"""

from __future__ import annotations

import ast
import json
import re
import sys
from pathlib import Path
from typing import TYPE_CHECKING, Any, cast

import pytest

from amane.app.alerts import AlertBoard, refresh_dependency_alerts
from amane.config import HotSettings
from amane.dependencies.base import Context, DependencyAction, DependencyError, DependencyState, TrialError
from amane.dependencies.journal import Journal
from amane.dependencies.programs import Asset, GithubProgram
from amane.dependencies.records import RecordBook
from amane.dependencies.registry import build_dependencies
from amane.dependencies.service import DependencyService
from amane.enums import BrowserBackendName
from amane.net.backends import _module_probe
from amane.net.browser import CamoufoxBackend
from amane.net.corner_window import default_available
from tests.dependencies.fakes import HERE, Site, Steps, sha, zipped

if TYPE_CHECKING:
    from amane.cloud115.connection import ConnectionHub
    from amane.dependencies.base import Dependency
    from amane.llm.local_service import LocalServiceManager
    from amane.net.surfshark import NodeCatalog

ROOT = Path(__file__).resolve().parents[2]
SCRIPTS = ("scripts/build_windows_app.ps1", "scripts/build_macos_app.sh")

# 在 conftest 的自动夹具换掉它们之前记下真的实现 (下面的用例只喂假的 camoufox, 不起浏览器).
_REAL_LAUNCH = CamoufoxBackend._launch
_REAL_AVAILABLE = default_available

EXE = "camoufox.exe" if sys.platform == "win32" else "camoufox"


# ---------------------------------------------------------------- 打包脚本 (不变量 5)


@pytest.mark.parametrize("script", SCRIPTS)
def test_build_script_bundles_camoufox(script: str) -> None:
    text = (ROOT / script).read_text(encoding="utf-8")
    for module in ("camoufox", "playwright"):
        assert not re.search(rf"--exclude-module {module}\b", text), module
    for flag in (
        "--collect-all camoufox",
        "--collect-all playwright",
        "--collect-all fpgen",
        "--collect-all language_tags",
        "--copy-metadata camoufox",
        "--copy-metadata playwright",
        "ensure_fpgen_model",
    ):
        assert flag in text, flag
    assert "--exclude-module patchright" in text


# ---------------------------------------------------------------- 依赖项


def context(tmp_path: Path, site: Site | None = None) -> Context:
    hot = HotSettings()
    return Context(lambda: hot, tmp_path, site or Site(), RecordBook(tmp_path))


def item(ctx: Context, name: str) -> Dependency:
    items = build_dependencies(
        ctx,
        llm_service=cast("LocalServiceManager", None),
        hub=cast("ConnectionHub", None),
        catalog=cast("NodeCatalog", None),
    )
    return next(found for found in items if found.name == name)


def package(version: str) -> bytes:
    return zipped({EXE: f"browser {version}".encode(), "application.ini": b"[App]\nVersion=158.0.1\n"})


def pin(monkeypatch: pytest.MonkeyPatch, version: str, *, digest: str | None = None) -> Site:
    """把项目固定的浏览器版本换成一个几十字节的假包."""
    from amane.net import camoufox_program

    content = package(version)
    asset = Asset("camoufox-{version}.zip", digest or sha(content), whole=True)
    monkeypatch.setattr(
        camoufox_program,
        "CAMOUFOX",
        GithubProgram(name="camoufox", repo="owner/camoufox", version=version, assets={HERE: asset}),
    )
    return Site(files={f"camoufox-{version}.zip": content})


async def installed(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, version: str, **kwargs: Any
) -> tuple[Dependency, Steps]:
    site = pin(monkeypatch, version, **kwargs)
    browser = item(context(tmp_path, site), "camoufox")

    async def trial(path: Path) -> str:
        assert path.read_bytes().startswith(b"browser ")
        return "158.0.1"

    monkeypatch.setattr(browser, "trial", trial, raising=False)
    steps = Steps()
    await browser.act(DependencyAction.INSTALL, steps)
    return browser, steps


def active(tmp_path: Path) -> str | None:
    return RecordBook(tmp_path).read().choice("camoufox").version


def versions(tmp_path: Path) -> list[str]:
    folder = tmp_path / "tools" / "camoufox"
    return sorted(entry.name for entry in folder.iterdir()) if folder.is_dir() else []


@pytest.fixture
def packaged(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(sys, "frozen", True, raising=False)


@pytest.fixture
def source(monkeypatch: pytest.MonkeyPatch) -> None:
    """源码运行, 且 camoufox 自己的缓存里什么也没有."""
    monkeypatch.setattr("camoufox.multiversion.list_installed", list)


@pytest.mark.asyncio
@pytest.mark.usefixtures("packaged")
async def test_missing_browser_can_be_installed_from_the_page(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    pin(monkeypatch, "1.0.0")
    probe = await item(context(tmp_path), "camoufox").probe()

    assert probe.state is DependencyState.MISSING
    assert DependencyAction.INSTALL in probe.actions


@pytest.mark.asyncio
@pytest.mark.usefixtures("packaged")
async def test_install_verifies_tries_and_becomes_the_launched_browser(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    from amane.net.camoufox_program import browser_ready, configure, launch_kwargs

    configure(tmp_path)
    assert not browser_ready()
    with pytest.raises(DependencyError):
        launch_kwargs()

    browser, steps = await installed(monkeypatch, tmp_path, "1.0.0")

    probe = await browser.probe()
    assert (probe.state, probe.version) == (DependencyState.READY, "1.0.0")
    assert launch_kwargs() == {"executable_path": probe.path}
    assert browser_ready()
    assert probe.path is not None and Path(probe.path).is_file()
    assert "158.0.1" in steps.said[-1]


@pytest.mark.asyncio
@pytest.mark.usefixtures("packaged")
async def test_wrong_checksum_keeps_the_old_version(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    await installed(monkeypatch, tmp_path, "1.0.0")

    with pytest.raises(DependencyError, match="校验值"):
        await installed(monkeypatch, tmp_path, "2.0.0", digest="0" * 64)

    assert active(tmp_path) == "1.0.0"
    assert versions(tmp_path) == ["1.0.0"]


@pytest.mark.asyncio
@pytest.mark.usefixtures("packaged")
async def test_failed_trial_keeps_the_old_version(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    await installed(monkeypatch, tmp_path, "1.0.0")
    browser = item(context(tmp_path, pin(monkeypatch, "2.0.0")), "camoufox")

    async def broken(path: Path) -> str:
        raise RuntimeError("no window server")

    monkeypatch.setattr(browser, "trial", broken, raising=False)
    with pytest.raises(TrialError):
        await browser.act(DependencyAction.INSTALL, Steps())

    assert active(tmp_path) == "1.0.0"
    assert versions(tmp_path) == ["1.0.0"]
    probe = await browser.probe()
    assert (probe.state, probe.version) == (DependencyState.READY, "1.0.0")
    assert DependencyAction.INSTALL in probe.actions


@pytest.mark.asyncio
@pytest.mark.usefixtures("packaged")
async def test_roll_back_to_the_previous_version(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    await installed(monkeypatch, tmp_path, "1.0.0")
    browser, _ = await installed(monkeypatch, tmp_path, "2.0.0")
    assert (await browser.probe()).previous == "1.0.0"

    await browser.act(DependencyAction.ROLLBACK, Steps())

    assert active(tmp_path) == "1.0.0"
    assert versions(tmp_path) == ["1.0.0"]


@pytest.mark.asyncio
@pytest.mark.usefixtures("source")
async def test_source_run_leaves_camoufox_to_itself_until_installed(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    from amane.net.camoufox_program import browser_ready, configure, launch_kwargs

    configure(tmp_path)
    assert launch_kwargs() == {}
    assert browser_ready()

    browser, _ = await installed(monkeypatch, tmp_path, "1.0.0")
    assert launch_kwargs() == {"executable_path": (await browser.probe()).path}


def test_pinned_browser_is_the_one_the_package_pairs_with() -> None:
    import camoufox

    from amane.net.camoufox_program import CAMOUFOX

    paired = json.loads((Path(camoufox.__file__).parent / "browser-pin.json").read_text(encoding="utf-8"))
    assert f"v{CAMOUFOX.version}" == paired["tag"]
    assert CAMOUFOX.repo == paired["repo"]
    assert {platform for platform, _ in CAMOUFOX.assets} == {"win32", "darwin", "linux"}
    assert all(re.fullmatch(r"[0-9a-f]{64}", asset.sha256) for asset in CAMOUFOX.assets.values())


# ---------------------------------------------------------------- 每处启动 (不变量 3)


def test_every_launch_site_goes_through_launch_kwargs() -> None:
    missed = []
    for path in (ROOT / "src/amane").rglob("*.py"):
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for function in ast.walk(tree):
            if not isinstance(function, ast.FunctionDef | ast.AsyncFunctionDef):
                continue
            calls = {
                node.func.id if isinstance(node.func, ast.Name) else getattr(node.func, "attr", "")
                for node in ast.walk(function)
                if isinstance(node, ast.Call)
            }
            # ``launch_camoufox`` 的参数来自 ``camoufox_options``
            through = bool(calls & {"launch_kwargs", "camoufox_options"}) or function.name == "launch_once"  # 试运行
            if "AsyncCamoufox" in calls and not through:
                missed.append(f"{path.relative_to(ROOT)}:{function.name}")
    assert missed == []


class _Fake:
    """假的 ``AsyncCamoufox``: 只记下参数."""

    seen: list[dict[str, Any]]

    def __init__(self, **options: Any) -> None:
        self.seen.append(options)


@pytest.mark.asyncio
@pytest.mark.usefixtures("packaged")
async def test_launchers_use_the_installed_browser(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    from playwright.async_api import Browser

    from amane.enums import ForumWindowMode
    from amane.forum.launcher import camoufox_options
    from amane.forum.profile import ForumLaunchOptions
    from amane.net.camoufox_program import configure
    from amane.net.login_window import default_launcher

    configure(tmp_path)
    browser, _ = await installed(monkeypatch, tmp_path, "1.0.0")
    path = (await browser.probe()).path

    assert (
        camoufox_options(tmp_path, ForumLaunchOptions(None, ForumWindowMode.HEADLESS), display=True)["executable_path"]
        == path
    )

    seen: list[dict[str, Any]] = []
    fake = type("Fake", (_Fake,), {"seen": seen})
    monkeypatch.setattr("camoufox.async_api.AsyncCamoufox", fake)
    default_launcher(tmp_path, None)

    class Stack:
        async def enter_async_context(self, _context: object) -> object:
            return Browser.__new__(Browser)

    await _REAL_LAUNCH(CamoufoxBackend(proxy=None, default_timeout=1.0), cast("Any", Stack()))
    assert [options["executable_path"] for options in seen] == [path, path]


@pytest.mark.asyncio
@pytest.mark.usefixtures("packaged")
async def test_no_browser_means_no_corner_window(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    from amane.net.camoufox_program import configure

    monkeypatch.setattr(sys, "platform", "win32")
    configure(tmp_path)
    assert not _REAL_AVAILABLE()


# ---------------------------------------------------------------- patchright 与提示 (不变量 4)


@pytest.mark.asyncio
@pytest.mark.usefixtures("packaged")
async def test_packaged_app_says_patchright_is_not_used(tmp_path: Path) -> None:
    patchright = item(context(tmp_path), "patchright")
    probe = await patchright.probe()

    assert probe.detail == "打包版不用"
    assert probe.state is DependencyState.MISSING
    assert not patchright.wanted()


@pytest.mark.usefixtures("packaged")
def test_packaged_startup_alerts_skip_patchright_and_never_mention_uv(monkeypatch: pytest.MonkeyPatch) -> None:
    hot = HotSettings.model_validate({"network": {"browser": {"backend": ["solver", "patchright", "camoufox"]}}})
    board = AlertBoard()

    monkeypatch.setattr("amane.net.backends.module_available", lambda module: True)
    assert refresh_dependency_alerts(hot, board) == []
    monkeypatch.setattr("amane.net.backends.module_available", lambda module: False)
    assert refresh_dependency_alerts(hot, board) == ["camoufox"]
    assert ["uv " in alert.params["fix"] for alert in board.items()] == [False]


@pytest.mark.asyncio
@pytest.mark.usefixtures("packaged")
async def test_packaged_missing_package_hint_has_no_uv(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setattr("importlib.util.find_spec", lambda name: None)
    probe = await item(context(tmp_path), "camoufox").probe()

    assert probe.state is DependencyState.MISSING
    assert "uv " not in (probe.detail or "")


@pytest.mark.parametrize("language", ["zh-CN", "en"])
def test_alert_text_leaves_the_command_to_the_server(language: str) -> None:
    texts = (ROOT / f"web/src/i18n/locales/{language}/common.json").read_text(encoding="utf-8")
    assert "uv sync" not in texts


@pytest.mark.usefixtures("packaged")
def test_network_check_does_not_call_camoufox_usable_without_the_browser(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    from amane.net.camoufox_program import configure

    monkeypatch.setattr("amane.net.backends.module_available", lambda module: True)
    configure(tmp_path)
    probe = _module_probe(BrowserBackendName.CAMOUFOX, "camoufox")

    assert (probe.available, probe.detail) == (False, "camoufox 浏览器本体还没下载, 请到「依赖项」页下载")
    assert _module_probe(BrowserBackendName.PATCHRIGHT, "patchright").available


# ---------------------------------------------------------------- 提醒 (R-61: 只提醒, 不自动换)


def service(ctx: Context, browser: Dependency) -> DependencyService:
    return DependencyService([browser], ctx.hot, ctx.records, Journal(ctx.data_dir / "logs"))


@pytest.mark.asyncio
@pytest.mark.usefixtures("packaged")
async def test_reminds_when_the_package_pairs_with_another_browser(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    await installed(monkeypatch, tmp_path, "2.0.0")
    ctx = context(tmp_path, pin(monkeypatch, "2.0.0"))
    watched = service(ctx, item(ctx, "camoufox"))
    await watched.check(everything=False)
    assert not (await watched.overview()).rows[0].newer

    # 程序升级后配套的浏览器换了 (版本号比装着的小也算: 要的是配套, 不是更新)
    pin(monkeypatch, "1.0.0")
    await watched.tick()  # 间隔没到: 不重查
    assert not (await watched.overview()).rows[0].newer
    await watched.check(everything=False)
    row = (await watched.overview()).rows[0]

    assert row.newer and watched.newer() == {"camoufox"}
    assert row.check is not None and row.check.latest == "1.0.0"
    assert row.auto_update is None
    assert DependencyAction.UPDATE not in row.probe.actions
    assert DependencyAction.INSTALL in row.probe.actions
    await watched.tick()
    assert active(tmp_path) == "2.0.0"  # 只提醒, 不自动换

    await installed(monkeypatch, tmp_path, "1.0.0")
    assert not (await watched.overview()).rows[0].newer
