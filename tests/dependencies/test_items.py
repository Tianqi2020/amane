"""各依赖项: 更新、试运行不通过时留在原来的版本、退回; 状态怎么判断."""

from __future__ import annotations

import json
import os
import sys
from contextlib import asynccontextmanager
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import TYPE_CHECKING, cast

import pytest

from amane.compilation.kinds import SoundScope
from amane.config import HotSettings
from amane.config.manager import AutoUpdatable, LocalServiceConfig, NfoLlmProvider
from amane.dependencies.base import (
    Context,
    Dependency,
    DependencyAction,
    DependencyError,
    DependencyState,
    Latest,
    TrialError,
)
from amane.dependencies.items import ollama as ollama_item
from amane.dependencies.items.ffmpeg import Ffmpeg
from amane.dependencies.items.installed import ClaudeCli, Psql, WinRar
from amane.dependencies.items.managed import ManagedProgram, ask_version
from amane.dependencies.items.mihomo import Mihomo
from amane.dependencies.items.ollama import Ollama
from amane.dependencies.items.upscaler import Upscaler
from amane.dependencies.programs import Asset
from amane.dependencies.records import RecordBook
from amane.dependencies.registry import build_dependencies
from amane.dependencies.replacements import WAIFU2X, WAIFU2X_BUILTIN
from amane.llm.local_service import ActionResult, LocalServiceManager, ServiceImpact, ServiceStatus
from amane.net.mihomo_line import LineError
from amane.net.mihomo_program import MIHOMO
from amane.sr.binary import get_binary_path
from amane.sr.tool import SrPreset, SrTool
from tests.dependencies.fakes import HERE, PINNED, PROGRAM, Site, Steps, sha, tool, zipped

if TYPE_CHECKING:
    from collections.abc import AsyncGenerator

    from amane.cloud115.connection import ConnectionHub
    from amane.dependencies.base import Report
    from amane.net.surfshark import NodeCatalog

ROOT = Path(__file__).resolve().parents[2]
SCRIPTS = pytest.mark.skipif(sys.platform == "win32", reason="用脚本冒充程序")


def context(tmp_path: Path, site: Site | None = None, hot: HotSettings | None = None) -> Context:
    settings = hot or HotSettings()
    return Context(lambda: settings, tmp_path, site or Site(), RecordBook(tmp_path))


def newer(version: str, content: bytes = PINNED) -> Latest:
    return Latest(version, "https://notes.example", f"https://dl.example/{version}", sha(content))


def site_with(*versions: str, content: bytes = PINNED) -> Site:
    return Site(files={"tool-1.0.0.pkg": PINNED} | {f"dl.example/{version}": content for version in versions})


def script(folder: Path, name: str, body: str) -> str:
    path = folder / name
    path.write_text(f"#!/bin/sh\n{body}\n", encoding="utf-8")
    path.chmod(0o755)
    return str(path)


# ---------------------------------------------------------------- 由本程序下载的


class Tool(ManagedProgram):
    name = "tool"
    program = tool()

    def __init__(self, context: Context) -> None:
        super().__init__(context)
        self.trial_fails: Exception | None = None
        self.restored = 0

    async def trial(self, path: Path, report: Report) -> None:
        assert path.read_bytes() == PROGRAM
        if self.trial_fails is not None:
            raise self.trial_fails

    async def restore(self, report: Report) -> None:
        self.restored += 1


def versions(item: ManagedProgram) -> list[str]:
    return sorted(path.name for path in (item.context.data_dir / "tools" / "tool").iterdir())


@pytest.mark.asyncio
async def test_update_then_roll_back(tmp_path: Path) -> None:
    item, steps = Tool(context(tmp_path, site_with("1.1.0", "1.2.0"))), Steps()
    probe = await item.probe()
    assert (probe.state, probe.actions) == (DependencyState.MISSING, [DependencyAction.INSTALL])
    await item.act(DependencyAction.INSTALL, steps)
    assert (await item.probe()).actions == []
    await item.update(newer("1.1.0"), steps)
    await item.update(newer("1.2.0"), steps)
    probe = await item.probe()
    assert (probe.version, probe.previous, probe.actions) == ("1.2.0", "1.1.0", [DependencyAction.ROLLBACK])
    assert probe.size == len(PROGRAM)
    assert versions(item) == ["1.1.0", "1.2.0"]  # 只留现在的和上一个
    await item.act(DependencyAction.ROLLBACK, steps)
    probe = await item.probe()
    assert (probe.version, probe.previous) == ("1.1.0", None)
    assert item.context.records.read().choice("tool").skipped == "1.2.0"
    assert versions(item) == ["1.1.0"]
    with pytest.raises(DependencyError, match="没有可以退回的版本"):
        await item.act(DependencyAction.ROLLBACK, steps)
    with pytest.raises(DependencyError, match="没有这个操作"):
        await item.act(DependencyAction.STOP, steps)


@pytest.mark.asyncio
async def test_rolling_back_to_the_pinned_version(tmp_path: Path) -> None:
    item = Tool(context(tmp_path, site_with("1.1.0")))
    await item.update(newer("1.1.0"), Steps())
    await item.act(DependencyAction.ROLLBACK, Steps())
    assert (await item.probe()).version == "1.0.0"


@pytest.mark.parametrize(
    ("failure", "skipped"),
    [(TrialError("新版起不来"), "1.2.0"), (DependencyError("现在的版本也不行"), None)],
)
@pytest.mark.asyncio
async def test_failed_trial_keeps_the_old_version(tmp_path: Path, failure: Exception, skipped: str | None) -> None:
    item = Tool(context(tmp_path, site_with("1.1.0", "1.2.0")))
    await item.update(newer("1.1.0"), Steps())
    item.trial_fails = failure
    with pytest.raises(type(failure), match=str(failure)):
        await item.update(newer("1.2.0"), Steps())
    probe = await item.probe()
    assert (probe.version, probe.previous) == ("1.1.0", "1.0.0")
    assert item.context.records.read().choice("tool").skipped == skipped


@pytest.mark.asyncio
async def test_not_updated_without_an_official_checksum(tmp_path: Path) -> None:
    item = Tool(context(tmp_path))
    with pytest.raises(DependencyError, match="校验值"):
        await item.update(Latest("1.1.0", "https://notes.example"), Steps())


@pytest.mark.asyncio
async def test_system_without_an_official_build(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    item = Tool(context(tmp_path))
    monkeypatch.setattr("platform.machine", lambda: "mips")
    probe = await item.probe()
    assert (probe.state, probe.detail, probe.actions) == (DependencyState.MISSING, "这个系统没有官方版本", [])
    assert not item.checks and not item.updates


# ---------------------------------------------------------------- mihomo


class Hub:
    """只记下试连时 115 的传输有没有停着."""

    def __init__(self) -> None:
        self.quieted = False

    @asynccontextmanager
    async def quiet(self) -> AsyncGenerator[None]:
        self.quieted = True
        try:
            yield
        finally:
            self.quieted = False


def line_settings(**changes: object) -> HotSettings:
    return HotSettings.model_validate(
        {
            "cloud115": {"repack_line_city": "de-fra"},
            "network": {"surfshark": {"private_key": "A" * 43 + "="}},
        }
        | changes
    )


@SCRIPTS
@pytest.mark.parametrize(
    ("hot", "working", "error", "tried"),
    [
        pytest.param(line_settings(), {"new"}, None, ["new"], id="连得上"),
        pytest.param(line_settings(), {"old"}, TrialError, ["new", "old"], id="只有旧版连得上"),
        pytest.param(line_settings(), set(), DependencyError, ["new", "old"], id="都连不上: 不怪新版"),
        pytest.param(line_settings(cloud115={}), set(), None, [], id="没选城市"),
        pytest.param(line_settings(network={}), set(), None, [], id="没填私钥"),
    ],
)
@pytest.mark.asyncio
async def test_mihomo_is_tried_on_the_real_line(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    hot: HotSettings,
    working: set[str],
    error: type[Exception] | None,
    tried: list[str],
) -> None:
    hub, seen = Hub(), []
    old = MIHOMO.path(tmp_path, MIHOMO.version)
    old.parent.mkdir(parents=True)
    old.write_bytes(PROGRAM)
    new = Path(script(tmp_path, "new", "exit 0"))

    async def city(code: str, *_: object) -> str:
        assert code == "de-fra"
        return "node"

    @asynccontextmanager
    async def line(program: Path, *_: object) -> AsyncGenerator[None]:
        assert hub.quieted
        seen.append("new" if program == new else "old")
        if seen[-1] not in working:
            raise LineError("连不通")
        yield

    monkeypatch.setattr("amane.dependencies.items.mihomo.surfshark_city", city)
    monkeypatch.setattr("amane.dependencies.items.mihomo.mihomo_line", line)
    item = Mihomo(context(tmp_path, hot=hot), cast("ConnectionHub", hub), cast("NodeCatalog", None))
    if error is None:
        await item.trial(new, Steps())
    else:
        with pytest.raises(DependencyError) as caught:
            await item.trial(new, Steps())
        assert type(caught.value) is error
    assert seen == tried and not hub.quieted


@SCRIPTS
@pytest.mark.asyncio
async def test_mihomo_that_does_not_run(tmp_path: Path) -> None:
    item = Mihomo(context(tmp_path, hot=line_settings()), cast("ConnectionHub", Hub()), cast("NodeCatalog", None))
    with pytest.raises(TrialError, match="返回错误 3: 坏了"):
        await item.trial(Path(script(tmp_path, "new", "echo 坏了; exit 3")), Steps())


def test_mihomo_output_is_the_line_used_last(tmp_path: Path) -> None:
    item = Mihomo(context(tmp_path), cast("ConnectionHub", Hub()), cast("NodeCatalog", None))
    assert item.output() is None
    for place in ("cloud115/line", "surfshark/run"):
        (tmp_path / place).mkdir(parents=True)
        (tmp_path / place / "mihomo.log").touch()
    os.utime(tmp_path / "surfshark/run/mihomo.log", (1, 1))
    assert item.output() == tmp_path / "cloud115/line/mihomo.log"


# ---------------------------------------------------------------- Ollama


@dataclass
class Service:
    """``LocalServiceManager`` 的替身."""

    running: bool = True
    working: int = 0
    restarts: list[bool] = field(default_factory=list)
    """依次几次重启成不成功."""
    done: list[str] = field(default_factory=list)

    async def status(self) -> ServiceStatus:
        return ServiceStatus(
            enabled=True,
            llm_enabled=True,
            local=True,
            port=1,
            running=self.running,
            version="1.0.0" if self.running else None,
            warn_not_running=False,
            model="fake-model",
            model_listed=True,
        )

    async def impact(self) -> ServiceImpact:
        return ServiceImpact(queued=5, running=self.working)

    async def start(self) -> ActionResult:
        return await self.restart()

    async def stop(self) -> ActionResult:
        return await self.restart()

    async def restart(self) -> ActionResult:
        self.done.append("restart")
        ok = self.restarts.pop(0) if self.restarts else True
        return ActionResult(ok=ok, message="已启动" if ok else "启动失败", status=await self.status())

    def start_env(self, _: LocalServiceConfig) -> dict[str, str]:
        return {"OLLAMA_MODELS": "/models"}


def fake_ollama() -> bytes:
    """官方包: 里面的程序用 ``OLLAMA_HOST`` 指定的端口启动 ``tests/fake_ollama.py``, 模型文件夹与不清理的变量缺一个就退出."""
    port = "${OLLAMA_HOST##*:}"
    body = (
        '[ "$OLLAMA_NOPRUNE$OLLAMA_MODELS$1" = "1/modelsserve" ] || exit 9\n'
        f'exec "{sys.executable}" "{ROOT / "tests" / "fake_ollama.py"}" "{port}"'
    )
    return zipped({"ollama": f"#!/bin/sh\n{body}\n".encode(), "lib/runner": b""})


@pytest.fixture
def ollama_program(monkeypatch: pytest.MonkeyPatch) -> None:
    program = replace(ollama_item.OLLAMA, assets={HERE: Asset("ollama.zip", whole=True)})
    monkeypatch.setattr(ollama_item, "OLLAMA", program)
    monkeypatch.setattr(Ollama, "program", program)


def ollama(tmp_path: Path, service: Service, content: bytes, model: str = "fake-model") -> Ollama:
    hot = HotSettings.model_validate({"llm": {"model": model, "local_service": {"enabled": True, "command": "ollama"}}})
    site = Site(files={"dl.example/2.0.0": content})
    return Ollama(context(tmp_path, site, hot), cast("LocalServiceManager", service))


@SCRIPTS
@pytest.mark.usefixtures("ollama_program")
@pytest.mark.asyncio
async def test_ollama_switches_only_after_the_new_version_works(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    content = fake_ollama()
    service, spoken = Service(), []

    async def speaks(_: Ollama) -> None:
        spoken.append(True)

    monkeypatch.setattr(Ollama, "_speaks", speaks)
    item = ollama(tmp_path, service, content)
    await item.update(newer("2.0.0", content), Steps())
    choice = item.context.records.read().choice("ollama")
    assert (choice.version, choice.previous) == ("2.0.0", "1.0.0")
    assert service.done == ["restart"] and spoken == [True]
    assert DependencyAction.ROLLBACK in (await item.probe()).actions
    await item.act(DependencyAction.ROLLBACK, Steps())
    assert item.context.records.read().choice("ollama").skipped == "2.0.0"
    assert ollama_item.OLLAMA.updated_path(tmp_path) is None  # 回到用户自己安装的那一份
    assert service.done == ["restart", "restart"]


@SCRIPTS
@pytest.mark.usefixtures("ollama_program")
@pytest.mark.parametrize(
    ("body", "model", "restarts", "says", "done"),
    [
        pytest.param(None, "missing-model", [], "看不到翻译模型", 1, id="看不到模型"),
        pytest.param(b"#!/bin/sh\nexit 4\n", "fake-model", [], r"一启动就退出了 \(返回值 4\)", 1, id="起不来"),
        pytest.param(None, "fake-model", [False, True], "启动失败", 2, id="换上后启动失败"),
    ],
)
@pytest.mark.asyncio
async def test_ollama_goes_back_when_the_new_version_does_not_work(
    tmp_path: Path, body: bytes | None, model: str, restarts: list[bool], says: str, done: int
) -> None:
    content = zipped({"ollama": body, "lib/runner": b""}) if body else fake_ollama()
    service = Service(restarts=restarts)
    item = ollama(tmp_path, service, content, model)
    with pytest.raises(TrialError, match=says):
        await item.update(newer("2.0.0", content), Steps())
    assert ollama_item.OLLAMA.updated_path(tmp_path) is None
    assert item.context.records.read().choice("ollama").skipped == "2.0.0"
    assert service.done == ["restart"] * done


@pytest.mark.asyncio
async def test_ollama_is_not_updated_while_translating(tmp_path: Path) -> None:
    service = Service(working=2)
    item = ollama(tmp_path, service, b"")
    assert await item.busy() == "有 2 个任务正在用翻译, 等它们做完再更新"
    service.working = 0
    assert await item.busy() is None


# ---------------------------------------------------------------- 超分


@pytest.mark.asyncio
async def test_upscaler_uses_the_updated_version(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    program = replace(WAIFU2X, assets={HERE: Asset("waifu2x.zip", whole=True)})
    for place in ("amane.dependencies.items.upscaler.WAIFU2X", "amane.sr.binary.WAIFU2X"):
        monkeypatch.setattr(place, program)
    monkeypatch.setattr(Upscaler, "program", program)
    content = zipped({f"top/{program.executable}": PROGRAM, "top/models/a.bin": b"m"})
    site = Site(files={"dl.example/20270101": content})
    item = Upscaler(context(tmp_path, site, HotSettings.model_validate({"sr": {"preset": SrPreset.WAIFU_PHOTO_2X}})))
    builtin = get_binary_path(SrTool.WAIFU2X, tmp_path)
    assert (await item.probe()).actions == [DependencyAction.INSTALL]
    builtin.parent.mkdir(parents=True)
    builtin.write_bytes(PROGRAM)
    builtin.chmod(0o755)
    assert (await item.probe()).version == WAIFU2X_BUILTIN

    async def works(*_: object) -> None:
        return

    monkeypatch.setattr(item, "trial", works)
    await item.update(newer("20270101", content), Steps())
    probe = await item.probe()
    assert (probe.version, probe.previous) == ("20270101", WAIFU2X_BUILTIN)
    updated = get_binary_path(SrTool.WAIFU2X, tmp_path)
    assert updated != builtin and (updated.parent / "models" / "a.bin").is_file()
    await item.act(DependencyAction.ROLLBACK, Steps())
    assert get_binary_path(SrTool.WAIFU2X, tmp_path) == builtin and builtin.is_file()


@SCRIPTS
@pytest.mark.parametrize(
    ("body", "says"),
    [
        ('while [ "$1" != "-o" ]; do shift; done; echo x > "$2"', None),
        ("exit 0", "放大失败 .*没有输出"),
        ("echo 没有显卡 >&2; exit 1", "返回值 1.*没有显卡"),
    ],
)
@pytest.mark.asyncio
async def test_upscaler_trial_enlarges_a_picture(tmp_path: Path, body: str, says: str | None) -> None:
    item, program = Upscaler(context(tmp_path)), Path(script(tmp_path, "new", body))
    if says is None:
        await item.trial(program, Steps())
    else:
        with pytest.raises(TrialError, match=says):
            await item.trial(program, Steps())


def test_real_esrgan_has_no_updates(tmp_path: Path) -> None:
    item = Upscaler(context(tmp_path, hot=HotSettings.model_validate({"sr": {"preset": SrPreset.REALESR_PHOTO_4X}})))
    assert not item.updates and not item.checks


# ---------------------------------------------------------------- 用户自己安装的


@SCRIPTS
@pytest.mark.parametrize(
    ("banner", "state", "version"),
    [
        ("RAR 7.23   Copyright", DependencyState.READY, "7.23"),
        ("RAR 7.01   Copyright", DependencyState.BROKEN, "7.01"),
        ("something else", DependencyState.BROKEN, None),
    ],
)
@pytest.mark.asyncio
async def test_winrar(tmp_path: Path, banner: str, state: DependencyState, version: str | None) -> None:
    hot = HotSettings.model_validate({"discard": {"rar_path": script(tmp_path, "rar", f"echo '{banner}'")}})
    probe = await WinRar(context(tmp_path, hot=hot)).probe()
    assert (probe.state, probe.version) == (state, version)


@pytest.mark.asyncio
async def test_programs_that_are_not_installed(tmp_path: Path) -> None:
    missing = str(tmp_path / "missing")
    hot = HotSettings.model_validate(
        {"discard": {"rar_path": missing}, "nfo_import": {"cli_path": missing}, "r18": {"psql_path": missing}}
    )
    for item in (WinRar, ClaudeCli, Psql):
        probe = await item(context(tmp_path, hot=hot)).probe()
        assert probe.state is DependencyState.MISSING and probe.detail
    with pytest.raises(DependencyError, match="起不来"):
        await ask_version(missing)


@SCRIPTS
@pytest.mark.parametrize(("after", "says"), [("2.0.0", None), ("1.0.0", "运行完仍是 1.0.0")])
@pytest.mark.asyncio
async def test_claude_updates_itself(tmp_path: Path, after: str, says: str | None) -> None:
    state = tmp_path / "version"
    state.write_text("1.0.0")
    cli = script(tmp_path, "claude", f'[ "$1" = update ] && printf {after} > "{state}" && echo done; cat "{state}"')
    hot = HotSettings.model_validate(
        {"nfo_import": {"llm_enabled": True, "provider": NfoLlmProvider.CLAUDE_CLI, "cli_path": cli}}
    )
    site = Site(pages={"@anthropic-ai/claude-code/latest": json.dumps({"version": "2.0.0"})})
    item = ClaudeCli(context(tmp_path, site, hot))
    assert item.wanted() and (await item.probe()).version == "1.0.0"
    latest = await item.latest()
    assert latest is not None
    if says is None:
        await item.update(latest, Steps())
        assert (await item.probe()).version == "2.0.0"
    else:
        with pytest.raises(DependencyError, match=says):
            await item.update(latest, Steps())


# ---------------------------------------------------------------- 转码


@SCRIPTS
@pytest.mark.parametrize(
    ("body", "says"),
    [
        ("exit 0", None),
        ("echo No capable devices found >&2; exit 1", "不能转码: .*No capable devices"),
        ('case "$*" in *libvmaf*) echo no such model >&2; exit 1;; esac', "no such model"),
    ],
)
@pytest.mark.asyncio
async def test_ffmpeg_trial_encodes_and_scores(tmp_path: Path, body: str, says: str | None) -> None:
    item, program = Ffmpeg(context(tmp_path), lambda: False), Path(script(tmp_path, "ffmpeg", body))
    if says is None:
        await item.trial(program, Steps())
    else:
        with pytest.raises(TrialError, match=says):
            await item.trial(program, Steps())


@pytest.mark.asyncio
async def test_ffmpeg_is_wanted_by_transcoding_or_sound_prints(tmp_path: Path) -> None:
    hot, working = HotSettings(), [True]
    item = Ffmpeg(context(tmp_path, hot=hot), lambda: working[0])
    assert item.wanted() and await item.busy() == "正在转码或取声纹"
    hot.compilation.sound_fill = SoundScope.OFF
    assert not item.wanted()
    hot.transcode.output_folder, working[0] = str(tmp_path), False
    assert item.wanted() and await item.busy() is None


# ---------------------------------------------------------------- 登记表


def test_registry_matches_the_setting_and_the_texts(tmp_path: Path) -> None:
    items = build_dependencies(
        context(tmp_path),
        llm_service=cast("LocalServiceManager", Service()),
        hub=cast("ConnectionHub", Hub()),
        catalog=cast("NodeCatalog", None),
    )
    names = [item.name for item in items]
    assert len(set(names)) == len(names)
    assert {item.name for item in items if type(item).update is not Dependency.update} == set(AutoUpdatable)
    for language in ("zh-CN", "en"):
        texts = json.loads((ROOT / f"web/src/i18n/locales/{language}/dependencies.json").read_text(encoding="utf-8"))
        assert set(texts["items"]) == set(names)
        settings = json.loads((ROOT / f"web/src/i18n/locales/{language}/settings.json").read_text(encoding="utf-8"))
        assert set(settings["fields"]["dependencies"]["auto_update"]["$"]["options"]) == set(AutoUpdatable)
