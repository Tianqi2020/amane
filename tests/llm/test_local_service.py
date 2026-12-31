"""本机翻译服务的启停: 配置校验、只对本机生效、不重复起、启动超时、脱离父进程树、核对可执行文件、日志尾部、``/api/ps`` 解析.

服务一律用 ``tests/fake_ollama.py`` 在随机端口上模拟, 日志写进 tmp_path; 不碰真的 Ollama (11434).
"""

import asyncio
import json
import os
import signal
import socket
import subprocess
import sys
import time
from collections.abc import AsyncIterator, Callable, Iterator
from pathlib import Path
from typing import cast

import httpx2
import pytest
import pytest_asyncio
from pydantic import ValidationError

from amane.config import ColdSettings, ConfigManager, HotSettings, LLMConfig
from amane.config.manager import LocalServiceConfig
from amane.db.models import TaskType
from amane.db.repository import Repository
from amane.dependencies.records import Choice, RecordBook
from amane.dependencies.replacements import OLLAMA
from amane.llm import local_service, service_process
from amane.llm.local_service import (
    ErrorCode,
    LocalServiceError,
    LocalServiceManager,
    exe_matches,
    local_endpoint,
    parse_loaded_models,
    read_log_tail,
)
from amane.llm.service_process import (
    SpawnError,
    SpawnTimeout,
    build_windows_command_line,
    build_windows_spawn_script,
    listener_pid,
    pid_alive,
    process_exe,
    spawn_detached,
    terminate_tree,
)
from tests.helpers import LOAD_TOLERANT_TIMEOUT

FAKE = Path(__file__).resolve().parents[1] / "fake_ollama.py"
# 虚拟环境里的 python.exe 只是启动器, 真正监听的是它背后的基础解释器: 配置里要写后者, 中止时才按完整路径核对得上.
PYTHON = os.path.realpath(getattr(sys, "_base_executable", sys.executable))
WINDOWS = sys.platform == "win32"


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def answers(port: int) -> bool:
    try:
        return httpx2.get(f"http://127.0.0.1:{port}/api/version", timeout=2.0, trust_env=False).status_code == 200
    except httpx2.HTTPError:
        return False


def wait_until(predicate: Callable[[], bool], seconds: float = 20.0) -> bool:
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.2)
    return predicate()


class _FakeRepo:
    def __init__(self) -> None:
        self.calls: list[tuple[str, int]] = []

    async def count_tasks(self, statuses: object = None, task_types: object = None, **_: object) -> int:
        names = [s.value for s in cast("list", statuses)]
        self.calls.append((names[0], len(cast("list", task_types))))
        return 3 if names == ["queued"] else 1


def make_config(tmp_path: Path, port: int, **service: object) -> ConfigManager:
    local = LocalServiceConfig.model_validate(
        {"enabled": True, "command": PYTHON, "args": [str(FAKE), str(port)], "start_timeout": 30, **service}
    )
    llm = LLMConfig(enabled=True, api_key="k", base_url=f"http://127.0.0.1:{port}/v1", local_service=local)
    return ConfigManager(cold=ColdSettings(log_dir=tmp_path / "logs"), hot=HotSettings(llm=llm))


def make_manager(config: ConfigManager, repo: _FakeRepo | None = None, **kwargs: float) -> LocalServiceManager:
    return LocalServiceManager(config, cast("Repository", repo or _FakeRepo()), poll_interval=0.1, **kwargs)


@pytest.fixture
def port() -> int:
    return free_port()


@pytest.fixture
def cleanup_port(port: int) -> Iterator[None]:
    """用例结束时结束仍占着 ``port`` 的进程 (整棵树)."""
    yield
    pid = listener_pid(port)
    if pid is not None:
        terminate_tree(pid, force=True)
        wait_until(lambda: listener_pid(port) is None, 10)


@pytest_asyncio.fixture
async def manager(tmp_path: Path, port: int, cleanup_port: None) -> AsyncIterator[LocalServiceManager]:
    yield make_manager(make_config(tmp_path, port))


@pytest.fixture(autouse=True)
def _patient_powershell(monkeypatch: pytest.MonkeyPatch) -> None:
    """满载的 Windows CI 上 PowerShell 首次启动能超过 30 秒, 这里不考它的快慢."""
    monkeypatch.setattr(service_process, "_SPAWN_TIMEOUT_SECONDS", 4 * LOAD_TOLERANT_TIMEOUT)


# ---------------------------------------------------------------------------- 配置与纯函数


@pytest.mark.parametrize(
    ("payload", "ok"),
    [
        ({}, True),
        ({"enabled": True, "command": "ollama"}, True),
        ({"enabled": True}, False),
        ({"enabled": True, "command": "   "}, False),
        ({"command": "x", "start_timeout": 0.5}, False),
        ({"command": "x", "start_timeout": 601}, False),
        ({"env": {"OLLAMA_MODELS": r"C:\m"}}, True),
        ({"env": {"": "v"}}, False),
        ({"env": {"A=B": "v"}}, False),
        ({"env": {"A": "x\0y"}}, False),
        ({"args": ["serve", "a\0"]}, False),
        ({"unknown": 1}, False),
    ],
)
def test_local_service_config_validation(payload: dict[str, object], ok: bool) -> None:
    if ok:
        LocalServiceConfig.model_validate(payload)
    else:
        with pytest.raises(ValidationError):
            LocalServiceConfig.model_validate(payload)


def test_local_service_defaults_are_off() -> None:
    cfg = LocalServiceConfig()
    assert (cfg.enabled, cfg.command, cfg.args, cfg.env, cfg.log_file) == (False, "", ["serve"], {}, "")
    assert LLMConfig().local_service == cfg


@pytest.mark.parametrize(
    ("url", "expected"),
    [
        ("http://127.0.0.1:11434/v1", ("127.0.0.1", 11434)),
        ("http://localhost:11434/v1", ("localhost", 11434)),
        ("http://LOCALHOST/v1", ("localhost", 80)),
        ("http://[::1]:8080/v1", ("::1", 8080)),
        ("https://localhost/v1", ("localhost", 443)),
        ("http://192.168.1.50:11434/v1", None),
        ("http://127.0.0.2:11434/v1", None),
        ("https://api.openai.com/v1", None),
        ("http://localhost.evil.com:11434/v1", None),
        ("http://127.0.0.1:notaport/v1", None),
        ("", None),
    ],
)
def test_local_endpoint_only_loopback(url: str, expected: tuple[str, int] | None) -> None:
    ep = local_endpoint(url)
    assert (None if ep is None else (ep.host, ep.port)) == expected


def test_parse_loaded_models_skips_malformed() -> None:
    data = {
        "models": [
            {"name": "a", "size_vram": 5, "expires_at": "2026-01-01T00:00:00+00:00"},
            {"model": "b", "size_vram": "big", "expires_at": 7},
            {"name": "", "size_vram": 1},
            "x",
            {"size_vram": 1},
            {"name": "c", "size_vram": True},
        ]
    }
    models = parse_loaded_models(data)
    assert [(m.name, m.size_vram, m.expires_at) for m in models] == [
        ("a", 5, "2026-01-01T00:00:00+00:00"),
        ("b", None, None),
        ("c", None, None),
    ]
    assert parse_loaded_models({"models": None}) == []
    assert parse_loaded_models([]) == []


def test_exe_matches_by_path_or_name(tmp_path: Path) -> None:
    exe = tmp_path / "ollama.exe"
    assert exe_matches(str(exe), str(exe))
    # 配了完整路径: 只按路径比, 别处同名的程序不算.
    assert not exe_matches(str(tmp_path / "other" / "OLLAMA.EXE"), str(exe))
    # 配的是裸名: 按名字 (不含扩展名, 不分大小写) 比.
    assert exe_matches(str(tmp_path / "other" / "OLLAMA.EXE"), "ollama")
    assert exe_matches("/usr/bin/ollama", "ollama")
    assert not exe_matches(str(tmp_path / "python.exe"), str(exe))
    assert not exe_matches(None, str(exe))
    assert not exe_matches("", str(exe))


def test_read_log_tail_large_file_and_bad_bytes(tmp_path: Path) -> None:
    path = tmp_path / "svc.log"
    with path.open("wb") as fh:
        for i in range(20000):
            fh.write(f"line {i:06d} padding padding padding\n".encode())
        fh.write(b"bad \xff\xfe bytes\n")
        fh.write("中文行\n".encode())
    size = path.stat().st_size
    assert size > 600_000
    tail = read_log_tail(path, 3)
    assert tail.lines == ["line 019999 padding padding padding", "bad \ufffd\ufffd bytes", "中文行"]
    assert tail.size == size and tail.exists and tail.modified_at is not None and tail.truncated

    # 读取窗口小于文件: 窗口起点落在一行中间, 头一行丢弃; 总量有界.
    small = read_log_tail(path, 2000, max_bytes=1000)
    assert small.truncated
    assert 0 < len(small.lines) < 40
    assert all(line.startswith(("line ", "bad ", "中文")) for line in small.lines)

    short = tmp_path / "short.log"
    short.write_text("a\nb\n", encoding="utf-8")
    result = read_log_tail(short, 10)
    assert result.lines == ["a", "b"] and not result.truncated

    gone = read_log_tail(tmp_path / "nope.log", 5)
    assert not gone.exists and gone.lines == [] and gone.size == 0


def test_windows_command_line_quoting() -> None:
    line = build_windows_command_line(
        [r"C:\Program Files\Ollama\ollama.exe", "serve", r"D:\dir with space\\"],
        {"OLLAMA_MODELS": r"C:\m&m", "OLLAMA_MAX_LOADED_MODELS": "1"},
        Path(r"C:\logs\svc.log"),
    )
    cmd = str(Path(os.environ.get("SYSTEMROOT", r"C:\Windows")) / "System32" / "cmd.exe")
    assert line == (
        f'"{cmd}" /d /v:off /s /c "set "OLLAMA_MODELS=C:\\m&m" & set "OLLAMA_MAX_LOADED_MODELS=1" & '
        '"C:\\Program Files\\Ollama\\ollama.exe" "serve" "D:\\dir with space\\\\\\\\" >> "C:\\logs\\svc.log" 2>&1"'
    )


@pytest.mark.parametrize(
    ("argv", "env"),
    [
        (["a", 'b"c'], {}),
        (["a", "100%"], {}),
        (["a", "x\ny"], {}),
        (["a"], {"K": 'v"'}),
        (["a"], {"K": "%PATH%"}),
        (["a"], {"": "v"}),
        (["a"], {"A=B": "v"}),
        (["a"], {"A B": "v"}),
        (["a"], {"A!": "v"}),
        (["a"], {"1": "v"}),
    ],
)
def test_windows_command_line_rejects_unescapable(argv: list[str], env: dict[str, str]) -> None:
    with pytest.raises(SpawnError):
        build_windows_command_line(argv, env, Path("log.txt"))


# ---------------------------------------------------------------------------- 启停 (真实进程)


@pytest.mark.asyncio
async def test_start_spawns_service_logs_and_reports_status(
    manager: LocalServiceManager, tmp_path: Path, port: int
) -> None:
    result = await manager.start()
    assert result.ok and not result.already_running, result.message
    assert result.status.running and result.status.version == "0.0.0-fake"
    assert result.status.process is not None and result.status.process.pid == listener_pid(port)
    assert [(m.name, m.size_vram) for m in result.status.models] == [
        ("fake-model:latest", 8_600_000_000),
        ("no-vram", None),
    ]
    assert result.status.last_action is not None and result.status.last_action.action == "start"

    log = (tmp_path / "logs" / "translation-service.log").read_text(encoding="utf-8", errors="replace")
    assert log.startswith("=== amane 于 ") and " 启动 ===" in log.splitlines()[0]
    assert wait_until(
        lambda: (
            "fake ollama listening"
            in (tmp_path / "logs" / "translation-service.log").read_text(encoding="utf-8", errors="replace")
        )
    )
    tail = await manager.log_tail(50)
    assert tail.exists and any("fake ollama" in line for line in tail.lines)

    stopped = await manager.stop()
    assert stopped.ok and not stopped.status.running
    assert listener_pid(port) is None


@pytest.mark.asyncio
async def test_start_when_already_running_does_not_spawn_second(
    manager: LocalServiceManager, tmp_path: Path, port: int
) -> None:
    first = await manager.start()
    pid = listener_pid(port)
    assert first.ok and pid is not None
    log = tmp_path / "logs" / "translation-service.log"
    banners = log.read_text(encoding="utf-8", errors="replace").count("=== amane 于")

    second = await manager.start()
    assert second.ok and second.already_running
    assert listener_pid(port) == pid
    assert log.read_text(encoding="utf-8", errors="replace").count("=== amane 于") == banners


@pytest.mark.asyncio
async def test_start_appends_to_existing_log(manager: LocalServiceManager, tmp_path: Path, port: int) -> None:
    log = tmp_path / "logs" / "translation-service.log"
    log.parent.mkdir(parents=True)
    log.write_text("old line\n", encoding="utf-8")
    assert (await manager.start()).ok
    text = log.read_text(encoding="utf-8", errors="replace")
    assert text.startswith("old line\n=== amane 于 ")


@pytest.mark.asyncio
async def test_start_timeout_reports_log_and_leaves_process(tmp_path: Path, port: int, cleanup_port: None) -> None:
    pidfile = tmp_path / "pid"
    config = make_config(
        tmp_path, port, args=[str(FAKE), str(port), "--no-listen", "--pidfile", str(pidfile)], start_timeout=5
    )
    manager = make_manager(config)
    result = await manager.start()
    try:
        assert not result.ok
        assert "5 秒" in result.message and "没有被强行结束" in result.message
        assert any("fake ollama booting" in line for line in result.log_tail)
        assert not result.status.running
        assert result.status.last_action is not None and not result.status.last_action.ok
        pid = int(pidfile.read_text())
        assert pid_alive(pid)
    finally:
        if pidfile.exists():
            terminate_tree(int(pidfile.read_text()), force=True)


@pytest.mark.asyncio
async def test_start_reports_immediate_exit_with_log(tmp_path: Path, port: int, cleanup_port: None) -> None:
    config = make_config(tmp_path, port, args=["-c", "import sys; print('boom: bad model dir'); sys.exit(3)"])
    result = await make_manager(config).start()
    assert not result.ok
    assert "马上退出" in result.message
    assert any("boom: bad model dir" in line for line in result.log_tail)


@pytest.mark.asyncio
@pytest.mark.parametrize("value", ["alpha", "beta"])
async def test_env_and_log_file_reach_the_service(tmp_path: Path, port: int, cleanup_port: None, value: str) -> None:
    """``env`` 的取值决定服务看到的环境变量, ``log_file`` 决定输出写到哪里 (相对路径相对日志目录)."""
    code = "import os; print('ENV=' + os.environ.get('AMANE_TEST_VAR', ''))"
    config = make_config(
        tmp_path, port, args=["-c", code], env={"AMANE_TEST_VAR": value}, log_file=f"custom-{value}.log"
    )
    result = await make_manager(config).start()
    assert not result.ok
    assert any(line.strip() == f"ENV={value}" for line in result.log_tail)
    assert f"ENV={value}" in (tmp_path / "logs" / f"custom-{value}.log").read_text(encoding="utf-8")
    assert not (tmp_path / "logs" / "translation-service.log").exists()


@pytest.mark.asyncio
async def test_start_missing_command_is_config_error(tmp_path: Path, port: int) -> None:
    config = make_config(tmp_path, port, command=str(tmp_path / "no-such-service.exe"))
    with pytest.raises(LocalServiceError) as err:
        await make_manager(config).start()
    assert err.value.code is ErrorCode.CONFIG


@pytest.mark.asyncio
async def test_start_refuses_when_port_taken_by_non_responding_process(tmp_path: Path, port: int) -> None:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", port))
        sock.listen()
        result = await make_manager(make_config(tmp_path, port)).start()
    assert not result.ok and f"端口 {port} 已被进程" in result.message


@pytest.mark.asyncio
async def test_disabled_and_remote_are_rejected(tmp_path: Path, port: int) -> None:
    disabled = make_config(tmp_path, port, enabled=False)
    remote_llm = LLMConfig(
        enabled=True,
        api_key="k",
        base_url="http://192.168.1.50:11434/v1",
        local_service=LocalServiceConfig(enabled=True, command=sys.executable),
    )
    remote = ConfigManager(cold=ColdSettings(log_dir=tmp_path), hot=HotSettings(llm=remote_llm))
    for config, code in ((disabled, ErrorCode.DISABLED), (remote, ErrorCode.NOT_LOCAL)):
        manager = make_manager(config)
        for op in (manager.start, manager.stop, manager.restart):
            with pytest.raises(LocalServiceError) as err:
                await op()
            assert err.value.code is code
    status = await make_manager(remote).status()
    assert status.local is False and status.running is False and status.warn_not_running is False


@pytest.mark.asyncio
async def test_concurrent_operations_second_is_busy(tmp_path: Path, port: int, cleanup_port: None) -> None:
    config = make_config(tmp_path, port, args=[str(FAKE), str(port), "--delay", "1.5"])
    manager = make_manager(config)
    first = asyncio.create_task(manager.start())
    await asyncio.sleep(0.5)
    assert (await manager.status()).busy == "start"
    with pytest.raises(LocalServiceError) as err:
        await manager.stop()
    assert err.value.code is ErrorCode.BUSY
    assert (await first).ok
    assert (await manager.status()).busy is None


@pytest.mark.asyncio
async def test_stop_refuses_when_listener_is_not_the_configured_executable(tmp_path: Path, port: int) -> None:
    proc = subprocess.Popen(
        [sys.executable, str(FAKE), str(port)], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL
    )
    try:
        assert wait_until(lambda: answers(port))
        config = make_config(tmp_path, port, command=str(tmp_path / "ollama-not-python.exe"))
        manager = make_manager(config)
        with pytest.raises(LocalServiceError) as err:
            await manager.stop()
        assert err.value.code is ErrorCode.MISMATCH
        assert "已拒绝中止" in err.value.message and str(listener_pid(port)) in err.value.message
        with pytest.raises(LocalServiceError):
            await manager.restart()
        assert answers(port)  # 没被动
        assert (await manager.status()).last_action is not None
    finally:
        terminate_tree(proc.pid, force=True)
        proc.wait(timeout=10)


@pytest.mark.skipif(sys.platform == "win32", reason="用脚本冒充程序")
@pytest.mark.usefixtures("cleanup_port")
@pytest.mark.asyncio
async def test_version_from_the_dependency_page_is_started_and_can_be_stopped(
    tmp_path: Path, port: int, monkeypatch: pytest.MonkeyPatch
) -> None:
    """(fork) 「依赖项」页更新过之后, 启停的是更新到的版本, 不是设置里的那一份."""
    config = make_config(tmp_path, port, command=str(tmp_path / "installed" / "ollama"))
    config.cold.data_dir = tmp_path / "data"
    program = OLLAMA.path(config.cold.data_dir, "9.9.9")
    program.parent.mkdir(parents=True)
    program.write_text(f'#!/bin/sh\nexec "{PYTHON}" "$@"\n')
    program.chmod(0o755)
    RecordBook(config.cold.data_dir).choose(OLLAMA.name, Choice(version="9.9.9", previous="0.1"))
    manager = make_manager(config)
    assert (await manager.start()).ok

    exe = str(program)
    monkeypatch.setattr("amane.llm.local_service.process_exe", lambda _pid: exe)  # 脚本换成了解释器, 读到的不是它
    RecordBook(config.cold.data_dir).choose(OLLAMA.name, Choice(version="0.1", skipped="9.9.9"))
    assert (await manager.stop()).ok  # 退回之后, 停的还是正在运行的那一版
    assert listener_pid(port) is None


@pytest.mark.asyncio
async def test_stop_service_started_elsewhere_and_its_children(tmp_path: Path, port: int) -> None:
    """桌面快捷方式起的那份也要能停 (这里用普通 Popen 起, 不经 Amane, 配置的命令与它同名同路径); 它的子进程一并结束."""
    child_file = tmp_path / "child.pid"
    proc = subprocess.Popen(
        [sys.executable, str(FAKE), str(port), "--spawn-child", str(child_file)],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    child_pid = 0
    try:
        assert wait_until(lambda: answers(port) and child_file.exists() and child_file.read_text().strip() != "")
        child_pid = int(child_file.read_text())
        assert pid_alive(child_pid)
        result = await make_manager(make_config(tmp_path, port)).stop()
        assert result.ok and not result.status.running
        assert listener_pid(port) is None
        assert wait_until(lambda: not pid_alive(child_pid), 15), "子进程还活着"
    finally:
        if child_pid and pid_alive(child_pid):
            terminate_tree(child_pid, force=True)
        terminate_tree(proc.pid, force=True)
        proc.wait(timeout=10)


@pytest.mark.asyncio
async def test_stop_when_not_running_is_a_noop(manager: LocalServiceManager) -> None:
    result = await manager.stop()
    assert result.ok and "没有在运行" in result.message


@pytest.mark.asyncio
async def test_restart_replaces_process(manager: LocalServiceManager, port: int) -> None:
    assert (await manager.start()).ok
    old = listener_pid(port)
    result = await manager.restart()
    assert result.ok, result.message
    new = listener_pid(port)
    assert new is not None and new != old
    assert result.status.last_action is not None and result.status.last_action.action == "restart"


@pytest.mark.skipif(
    WINDOWS, reason="Windows 上无窗口进程的温和结束不可用, 直接强杀; 这里验证 POSIX 的 SIGTERM 超时后升级 SIGKILL"
)
@pytest.mark.asyncio
async def test_stop_escalates_to_kill_when_term_is_ignored(tmp_path: Path, port: int, cleanup_port: None) -> None:
    config = make_config(tmp_path, port, args=[str(FAKE), str(port), "--ignore-term"])
    manager = make_manager(config, stop_grace=1.0)
    assert (await manager.start()).ok
    result = await manager.stop()
    assert result.ok and "强制" in result.message
    assert listener_pid(port) is None


@pytest.mark.asyncio
async def test_status_warns_only_when_translation_would_run_but_service_is_down(tmp_path: Path, port: int) -> None:
    config = make_config(tmp_path, port)
    manager = make_manager(config)
    down = await manager.status()
    assert down.enabled and down.llm_enabled and down.local and not down.running and down.warn_not_running

    for update in ({"enabled": False}, {"api_key": None}):
        llm = config.hot.llm.model_copy(update=update)
        quiet = make_manager(ConfigManager(cold=config.cold, hot=HotSettings(llm=llm)))
        assert (await quiet.status()).warn_not_running is False
    unmanaged = make_config(tmp_path, port, enabled=False)
    assert (await make_manager(unmanaged).status()).warn_not_running is False


@pytest.mark.asyncio
async def test_status_reports_model_listing_and_models_dir(
    manager: LocalServiceManager, tmp_path: Path, port: int, monkeypatch: pytest.MonkeyPatch
) -> None:
    """状态报出: 配置的模型在不在 ``/api/tags`` 里 (供状态卡显示「模型不存在」)、启动环境有没有模型目录 (启动前就能看出)."""
    monkeypatch.delenv("OLLAMA_MODELS", raising=False)
    monkeypatch.setattr("amane.llm.service_detect._read_user_env_windows", lambda _name: None)
    config = manager._config
    down = await manager.status()
    assert down.model_listed is None and down.models_dir_set is False and down.model == config.hot.llm.model
    assert down.translation_pause is None
    result = await manager.start()
    assert result.ok, result.message
    assert result.status.model_listed is None  # 没配模型名: 判不了
    for model, listed in (("fake-model", True), ("other:8b", True), ("other", False), ("nope", False)):
        llm = config.hot.llm.model_copy(update={"model": model})
        again = make_manager(ConfigManager(cold=config.cold, hot=HotSettings(llm=llm)))
        assert (await again.status()).model_listed is listed, model
    with_dir = make_config(tmp_path, port, env={"OLLAMA_MODELS": "X"})
    assert (await make_manager(with_dir).status()).models_dir_set is True


@pytest.mark.asyncio
async def test_start_env_fills_models_dir_from_environment(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """起服务时设置里没填模型目录, 就带上 Amane 进程 / 用户环境里的 (12-15~19 的 404 根因); 设置里填了的不被覆盖."""
    monkeypatch.setattr("amane.llm.service_detect._read_user_env_windows", lambda _name: None)
    monkeypatch.setenv("OLLAMA_MODELS", "from-env")
    bare = make_config(tmp_path, 1).hot.llm.local_service
    assert LocalServiceManager.start_env(bare)["OLLAMA_MODELS"] == "from-env"
    filled = make_config(tmp_path, 1, env={"OLLAMA_MODELS": "from-settings"}).hot.llm.local_service
    assert LocalServiceManager.start_env(filled)["OLLAMA_MODELS"] == "from-settings"
    monkeypatch.delenv("OLLAMA_MODELS")
    assert "OLLAMA_MODELS" not in LocalServiceManager.start_env(bare)


@pytest.mark.asyncio
async def test_impact_counts_llm_tasks_only(tmp_path: Path, port: int) -> None:
    repo = _FakeRepo()
    impact = await make_manager(make_config(tmp_path, port), repo).impact()
    assert (impact.queued, impact.running) == (3, 1)
    states = [name for name, _ in repo.calls]
    assert states == ["queued", "running"]
    # 传给仓库的是 gpu_guard 里「会用 LLM」的类型 (不含 upscale 等).
    assert 0 < repo.calls[0][1] < len(list(TaskType))


# ---------------------------------------------------------------------------- 脱离进程树

_PARENT_SCRIPT = """
import json, sys, time, socket
from pathlib import Path
from amane.llm.service_process import spawn_detached
port = int(sys.argv[1]); log = Path(sys.argv[2]); fake = sys.argv[3]
handle = spawn_detached([sys.executable, fake, str(port)], env={}, log_path=log)
deadline = time.time() + 30
while time.time() < deadline:
    try:
        socket.create_connection(("127.0.0.1", port), timeout=1).close()
        break
    except OSError:
        time.sleep(0.2)
print(json.dumps({"pid": handle.pid}), flush=True)
time.sleep(600)
"""


@pytest.mark.asyncio
async def test_service_survives_parent_process_tree_kill(tmp_path: Path, port: int, cleanup_port: None) -> None:
    """父进程 (含它的整棵树, 就像开发版重启脚本做的) 被杀后, 按 ``spawn_detached`` 起的服务仍活着."""
    cmd = [sys.executable, "-I", "-c", _PARENT_SCRIPT, str(port), str(tmp_path / "svc.log"), str(FAKE)]
    if sys.platform == "win32":
        parent = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, creationflags=0x08000000)
    else:
        parent = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, start_new_session=True)
    try:
        assert parent.stdout is not None
        # 子进程的 structlog 也往标准输出写, 跳过非 JSON 行.
        line = b""
        while not line.startswith(b"{"):
            line = await asyncio.to_thread(parent.stdout.readline)
            assert line, "父进程没有输出启动结果就退出了"
        assert json.loads(line)["pid"] > 0
        assert answers(port)
        service_pid = listener_pid(port)
        assert service_pid is not None

        if sys.platform == "win32":
            # 开发版重启脚本的做法: 按父进程号杀整棵树.
            subprocess.run(["taskkill", "/PID", str(parent.pid), "/T", "/F"], capture_output=True, check=False)
        else:
            os.killpg(parent.pid, signal.SIGKILL)
        parent.wait(timeout=20)

        await asyncio.sleep(1.0)
        assert not pid_alive(parent.pid)
        assert answers(port)
        assert listener_pid(port) == service_pid
        assert process_exe(service_pid) is not None
        log = (tmp_path / "svc.log").read_text(encoding="utf-8", errors="replace")
        assert "fake ollama" in log
    finally:
        if parent.poll() is None:
            terminate_tree(parent.pid, force=True)
        if parent.stdout is not None:
            parent.stdout.close()


def test_spawn_detached_rejects_empty_command(tmp_path: Path) -> None:
    with pytest.raises(SpawnError):
        spawn_detached([], env={}, log_path=tmp_path / "x.log")


# ---------------------------------------------------------------------------- 评审第 1 轮补的用例

_INJECTION = "x’; [Console]::Out.WriteLine(‘INJECTED’); ’"
_WRITE_ARG = "import sys, pathlib; pathlib.Path(sys.argv[1]).write_text(sys.argv[2], encoding='utf-8')"


def test_windows_script_never_embeds_user_text_in_powershell_quotes(tmp_path: Path) -> None:
    """命令行与工作目录只以 base64 进脚本: 含 U+2019 等 PowerShell 也当单引号的字符, 不会出现在脚本里, 也就无从注入."""
    log = tmp_path / "Tom’s" / "svc.log"
    script = build_windows_spawn_script([sys.executable, "-c", "pass", _INJECTION], {}, log, log.parent)
    assert "INJECTED" not in script
    assert "’" not in script and "‘" not in script
    assert "Tom" not in script


@pytest.mark.skipif(not WINDOWS, reason="经 WMI / PowerShell 起进程是 Windows 专属")
def test_windows_spawn_with_curly_quotes_in_paths_and_injection_payload(tmp_path: Path) -> None:
    folder = tmp_path / "Tom’s dir"
    folder.mkdir()
    out = folder / "arg.txt"
    log = folder / "svc.log"
    handle = spawn_detached([sys.executable, "-c", _WRITE_ARG, str(out), _INJECTION], env={}, log_path=log, cwd=folder)
    assert wait_until(lambda: out.exists() and out.read_text(encoding="utf-8") == _INJECTION, 30)
    assert handle.pid > 0
    # 载荷只是一个普通参数, 没有被 PowerShell 执行: 服务端的 JSON 输出没被破坏, 日志里也没有 INJECTED 的输出.
    assert "INJECTED" not in log.read_text(encoding="utf-8", errors="replace") if log.exists() else True


@pytest.mark.skipif(not WINDOWS, reason="Windows 才有 PowerShell 与 WMI")
def test_windows_spawn_bad_cwd_gives_readable_message(tmp_path: Path) -> None:
    with pytest.raises(SpawnError) as err:
        spawn_detached([sys.executable], env={}, log_path=tmp_path / "svc.log", cwd=tmp_path / "no-such-dir")
    text = str(err.value)
    assert "�" not in text and "Win32_Process.Create" in text
    assert "返回码" in text  # 实测目录不存在时 WMI 回 8 (未知失败)


@pytest.mark.parametrize(
    ("stdout", "expected"),
    [
        (
            json.dumps({"error": "找不到路径 “X”"}, ensure_ascii=False),
            "找不到路径",
        ),  # catch 分支: 异常信息以 UTF-8 JSON 送出
        (json.dumps({"rc": 2, "pid": 0}), "拒绝访问"),
        (json.dumps({"rc": 3, "pid": 0}), "权限不足"),
        (json.dumps({"rc": 9, "pid": 0}), "路径不存在"),
        (json.dumps({"rc": 21, "pid": 0}), "参数无效"),
        (json.dumps({"rc": 77, "pid": 0}), "返回码 77"),
    ],
)
def test_windows_spawn_reports_wmi_failures_in_chinese(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, stdout: str, expected: str
) -> None:
    from amane.llm import service_process

    def fake_run(*_a: object, **_k: object) -> subprocess.CompletedProcess[bytes]:
        return subprocess.CompletedProcess([], 0, stdout=("﻿" + stdout).encode("utf-8"), stderr=b"")

    monkeypatch.setattr(service_process.subprocess, "run", fake_run)
    with pytest.raises(SpawnError) as err:
        service_process._spawn_windows([sys.executable], {}, tmp_path / "svc.log", None)
    assert expected in str(err.value)


@pytest.mark.asyncio
async def test_localhost_base_url_falls_through_unreachable_ipv6(
    tmp_path: Path, port: int, cleanup_port: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    """``localhost`` 先解析出 ::1 (没人听), 服务只听 127.0.0.1: 逐个地址试连, 仍认出它在运行."""
    real = socket.getaddrinfo

    def fake_getaddrinfo(host: object, *args: object, **kwargs: object) -> object:
        if host == "localhost":
            return [
                (socket.AF_INET6, socket.SOCK_STREAM, 6, "", ("::1", port, 0, 0)),
                (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("127.0.0.1", port)),
            ]
        return real(host, *args, **kwargs)  # pyright: ignore[reportArgumentType]

    monkeypatch.setattr("amane.llm.local_service.socket.getaddrinfo", fake_getaddrinfo)
    config = make_config(tmp_path, port)
    llm = config.hot.llm.model_copy(update={"base_url": f"http://localhost:{port}/v1"})
    manager = make_manager(ConfigManager(cold=config.cold, hot=HotSettings(llm=llm)))
    assert (await manager.start()).ok
    status = await manager.status()
    assert status.running and status.version == "0.0.0-fake" and not status.warn_not_running
    again = await manager.start()
    assert again.ok and again.already_running  # 不会因为 ::1 连不上而再起第二个
    assert (await manager.stop()).ok


def test_log_file_must_be_a_safe_log_path() -> None:
    for bad in ("../x.log", "a/../../x.log", "svc.txt", "svc"):
        with pytest.raises(ValidationError):
            LocalServiceConfig.model_validate({"log_file": bad})
    assert LocalServiceConfig.model_validate({"log_file": "sub/svc.LOG"}).log_file == "sub/svc.LOG"


@pytest.mark.asyncio
async def test_log_file_inside_data_dir_is_refused_but_log_dir_is_fine(tmp_path: Path, port: int) -> None:
    config = make_config(tmp_path, port, log_file=str(tmp_path / "data" / "sneaky.log"))
    config.cold.data_dir = tmp_path / "data"
    with pytest.raises(LocalServiceError) as err:
        await make_manager(config).log_tail(10)
    assert err.value.code is ErrorCode.CONFIG
    ok = make_config(tmp_path, port, log_file=str(tmp_path / "logs" / "inside.log"))
    ok.cold.data_dir = tmp_path / "data"
    assert (await make_manager(ok).log_tail(10)).exists is False


@pytest.mark.asyncio
async def test_log_tail_refused_when_management_is_off(tmp_path: Path, port: int) -> None:
    with pytest.raises(LocalServiceError) as err:
        await make_manager(make_config(tmp_path, port, enabled=False)).log_tail(10)
    assert err.value.code is ErrorCode.DISABLED


def test_read_log_tail_unreadable_path_reports_error_instead_of_raising(tmp_path: Path) -> None:
    folder = tmp_path / "is-a-dir.log"
    folder.mkdir()
    tail = read_log_tail(folder, 10)
    assert tail.lines == [] and tail.error and tail.exists is True


@pytest.mark.asyncio
async def test_stop_refuses_to_report_success_when_listener_cannot_be_read(
    manager: LocalServiceManager, port: int, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert (await manager.start()).ok
    monkeypatch.setattr("amane.llm.local_service.listener_pid", lambda _port: None)
    result = await manager.stop()
    assert not result.ok and "读不到监听它的进程" in result.message and result.status.running
    restarted = await manager.restart()
    assert not restarted.ok and restarted.message.startswith("重启未进行")
    assert "已启动" not in restarted.message
    monkeypatch.undo()
    assert (await manager.stop()).ok


@pytest.mark.skipif(WINDOWS, reason="Windows 上无窗口进程的温和结束不可用, 没有「温和超时再强杀」这一步")
@pytest.mark.asyncio
async def test_forced_kill_rechecks_the_listener_first(
    tmp_path: Path, port: int, cleanup_port: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    """温和结束没用、升级强杀前端口已换了进程 (pid 被复用): 不再动手."""
    config = make_config(tmp_path, port, args=[str(FAKE), str(port), "--ignore-term"])
    manager = make_manager(config, stop_grace=0.5)
    assert (await manager.start()).ok
    real_pid = listener_pid(port)
    calls = {"n": 0}

    def shifting(_port: int) -> int | None:
        calls["n"] += 1
        # 前几次 (找监听者、等待释放) 如实回答, 之后冒出另一个进程号.
        return real_pid if calls["n"] <= 3 else 999_999

    monkeypatch.setattr("amane.llm.local_service.listener_pid", shifting)
    result = await manager.stop()
    assert not result.ok and "不再强制结束" in result.message
    assert answers(port)


def test_windows_spawn_waits_90_seconds_and_tells_a_timeout_apart(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.undo()  # 撤掉 _patient_powershell, 看真正的时限
    waited: list[object] = []

    def slow(*_a: object, **kwargs: object) -> subprocess.CompletedProcess[bytes]:
        waited.append(kwargs["timeout"])
        raise subprocess.TimeoutExpired("powershell", 90)

    monkeypatch.setattr(service_process.subprocess, "run", slow)
    with pytest.raises(SpawnTimeout):
        service_process._spawn_windows([sys.executable], {}, tmp_path / "svc.log", None)
    assert waited == [90]


@pytest.mark.asyncio
async def test_spawn_timeout_still_finds_the_service_that_came_up(
    manager: LocalServiceManager, monkeypatch: pytest.MonkeyPatch
) -> None:
    real = local_service._spawn_with_banner

    def late(argv: list[str], env: dict[str, str], log: Path, cwd: Path | None) -> None:
        real(argv, env, log, cwd)  # 进程起来了, PowerShell 却没来得及返回
        raise SpawnTimeout("超时")

    monkeypatch.setattr(local_service, "_spawn_with_banner", late)

    result = await manager.start()

    assert result.ok, result.message


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX 才有僵尸进程")
def test_exited_service_is_reaped(tmp_path: Path) -> None:
    handle = spawn_detached([sys.executable, "-c", "pass"], env={}, log_path=tmp_path / "svc.log")

    def reaped() -> bool:
        try:
            os.kill(handle.pid, 0)
        except ProcessLookupError:
            return True
        return False

    assert wait_until(reaped, 30)
