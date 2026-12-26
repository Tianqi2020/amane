"""全机测试排队插件 (tests/pytest_slot_queue.py). 一律用临时锁目录, 不碰真实名额."""

import io
import os
import subprocess
import sys
import textwrap
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from tests import pytest_slot_queue as psq

REPO_ROOT = Path(__file__).resolve().parent.parent


@pytest.fixture
def clean_env(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Path:
    """去掉会影响插件的环境变量 (本测试自己可能就跑在 CI / xdist worker 里), 锁目录指到临时目录."""
    for key in (
        "CI",
        "GITHUB_ACTIONS",
        "PYTEST_XDIST_WORKER",
        *(k for k in os.environ if k.startswith("AMANE_PYTEST_")),
    ):
        monkeypatch.delenv(key, raising=False)
    slot_dir = tmp_path / "slots"
    monkeypatch.setenv(psq.ENV_SLOT_DIR, str(slot_dir))
    monkeypatch.setenv(psq.ENV_TEMPROOT, str(tmp_path))  # 不让被测插件去动真实的临时目录
    monkeypatch.setattr(psq, "_held", None)
    return slot_dir


def _settings(slot_dir: Path, **kw: float) -> psq.Settings:
    base = {"slots": 3, "workers": 4, "timeout": 1.0, "poll": 0.01}
    base.update(kw)
    return psq.Settings(
        slot_dir=slot_dir,
        slots=int(base["slots"]),
        workers=int(base["workers"]),
        timeout=base["timeout"],
        poll=base["poll"],
    )


def test_clamp_numprocesses() -> None:
    clamp = psq.clamp_numprocesses
    assert clamp("logical", 4) == (4, True)
    assert clamp("auto", 4) == (4, True)
    assert clamp(16, 4) == (4, True)
    assert clamp(4, 4) == (4, False)
    assert clamp(2, 4) == (2, False)
    assert clamp(0, 4) == (0, False)
    assert clamp(None, 4) == (None, False)


def test_cmdline_main_rewrites_and_reports(clean_env: Path, capfd: pytest.CaptureFixture[str]) -> None:
    for original, expected in [("logical", 4), ("auto", 4), (9, 4), (3, 3), (0, 0), (None, None)]:
        config = SimpleNamespace(option=SimpleNamespace(numprocesses=original))
        psq._rewrite_numprocesses(config)  # type: ignore[arg-type]
        assert config.option.numprocesses == expected
    # 没有 xdist 时 (无 numprocesses 选项) 不报错
    psq._rewrite_numprocesses(SimpleNamespace(option=SimpleNamespace()))  # type: ignore[arg-type]


def test_cmdline_main_prints_chinese_note(clean_env: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    buf = io.StringIO()
    monkeypatch.setattr(sys, "__stderr__", buf)
    config = SimpleNamespace(option=SimpleNamespace(numprocesses="logical"))
    psq._rewrite_numprocesses(config)  # type: ignore[arg-type]
    assert "-n logical 已改为 -n 4" in buf.getvalue()


def test_ci_and_escape_hatch_skip(clean_env: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    for key, value in [("CI", "true"), ("GITHUB_ACTIONS", "true"), (psq.ENV_NO_QUEUE, "1")]:
        monkeypatch.setenv(key, value)
        assert psq.queue_disabled()
        config = SimpleNamespace(option=SimpleNamespace(numprocesses="logical"), getoption=lambda *_a, **_k: False)
        psq._rewrite_numprocesses(config)  # type: ignore[arg-type]
        assert config.option.numprocesses == "logical"
        psq.pytest_configure(config)  # type: ignore[arg-type]
        assert psq._held is None
        assert not clean_env.exists()
        monkeypatch.delenv(key)
    monkeypatch.setenv("CI", "0")
    assert not psq.queue_disabled()


def test_worker_does_not_take_slot(clean_env: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    config = SimpleNamespace(option=SimpleNamespace(numprocesses="logical"), getoption=lambda *_a, **_k: False)
    monkeypatch.setenv("PYTEST_XDIST_WORKER", "gw0")
    psq._rewrite_numprocesses(config)  # type: ignore[arg-type]
    psq.pytest_configure(config)  # type: ignore[arg-type]
    assert config.option.numprocesses == "logical"
    assert psq._held is None
    assert not clean_env.exists()
    # 以 config.workerinput 判定的 worker 同样不抢
    monkeypatch.delenv("PYTEST_XDIST_WORKER")
    config.workerinput = {}
    psq.pytest_configure(config)  # type: ignore[arg-type]
    assert psq._held is None


def test_acquire_and_release(clean_env: Path) -> None:
    handles = [psq.try_acquire_slot(clean_env, 3) for _ in range(3)]
    assert all(h is not None for h in handles)
    assert sorted(h.index for h in handles if h) == [0, 1, 2]
    assert psq.try_acquire_slot(clean_env, 3) is None  # 全满
    handles[1].release()  # type: ignore[union-attr]
    again = psq.try_acquire_slot(clean_env, 3)
    assert again is not None
    assert again.index == 1
    again.release()
    again.release()  # 重复释放无副作用
    for h in handles:
        h.release()  # type: ignore[union-attr]
    assert psq.try_acquire_slot(clean_env, 3) is not None


def test_configure_holds_and_unconfigure_releases(clean_env: Path) -> None:
    config = SimpleNamespace(getoption=lambda *_a, **_k: False)
    psq.pytest_configure(config)  # type: ignore[arg-type]
    assert psq._held is not None
    held = [psq.try_acquire_slot(clean_env, 3) for _ in range(2)]
    assert psq.try_acquire_slot(clean_env, 3) is None  # 占了一个, 只剩 2 个
    for h in held:
        h.release()  # type: ignore[union-attr]
    psq.pytest_unconfigure(config)  # type: ignore[arg-type]
    assert psq._held is None
    again = psq.try_acquire_slot(clean_env, 3)
    assert again is not None
    again.release()


_PRIORITY_SAMPLE = """
import os, sys

def _low():
    if sys.platform == "win32":
        import ctypes

        kernel32 = ctypes.WinDLL("kernel32")
        kernel32.GetCurrentProcess.restype = ctypes.c_void_p
        return kernel32.GetPriorityClass(ctypes.c_void_p(kernel32.GetCurrentProcess())) in (0x4000, 0x40)
    return os.nice(0) >= 10

def test_runs_in_a_low_priority_worker():
    assert "PYTEST_XDIST_WORKER" in os.environ
    assert _low()
"""


def test_workers_run_at_low_priority(tmp_path: Path, clean_env: Path) -> None:
    (tmp_path / "test_sample.py").write_text(_PRIORITY_SAMPLE, encoding="utf-8")
    result = subprocess.run(
        [
            *(sys.executable, "-m", "pytest", "-q", "-n", "1", "-p", "tests.pytest_slot_queue"),
            *("-p", "no:cacheprovider", f"--rootdir={tmp_path}", str(tmp_path / "test_sample.py")),
        ],
        cwd=tmp_path,
        env={**os.environ, "PYTHONPATH": str(REPO_ROOT)},
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=False,
        # 外层测试自己多半已是低优先级: 明写正常优先级起, 才验得出是插件降的
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0) | getattr(subprocess, "NORMAL_PRIORITY_CLASS", 0),
    )
    assert "1 passed" in result.stdout, result.stdout + result.stderr


def test_collect_only_takes_no_slot(clean_env: Path) -> None:
    psq.pytest_configure(SimpleNamespace(getoption=lambda *_a, **_k: True))  # type: ignore[arg-type]
    assert psq._held is None


def test_queue_waits_until_slot_freed(clean_env: Path) -> None:
    held = [psq.try_acquire_slot(clean_env, 2) for _ in range(2)]
    out = io.StringIO()
    sleeps: list[float] = []

    def sleep(seconds: float) -> None:
        sleeps.append(seconds)
        if len(sleeps) == 3:
            held[0].release()  # type: ignore[union-attr]

    handle = psq.acquire_slot(_settings(clean_env, slots=2, timeout=100, poll=1), out=out, sleep=sleep)
    assert handle.index == 0
    assert len(sleeps) == 3
    text = out.getvalue()
    assert "排队中: 前面还有 2 组在跑" in text
    assert "已拿到名额 1/2" in text
    handle.release()
    held[1].release()  # type: ignore[union-attr]


def test_queue_timeout(clean_env: Path) -> None:
    held = [psq.try_acquire_slot(clean_env, 1)]
    clock = [0.0]

    def sleep(seconds: float) -> None:
        clock[0] += seconds

    with pytest.raises(psq.QueueTimeoutError, match="排队超过 5 秒"):
        psq.acquire_slot(
            _settings(clean_env, slots=1, timeout=5, poll=1), out=io.StringIO(), sleep=sleep, monotonic=lambda: clock[0]
        )
    assert clock[0] == 5
    held[0].release()  # type: ignore[union-attr]


def test_configure_timeout_is_usage_error(clean_env: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(psq.ENV_SLOTS, "1")
    monkeypatch.setenv(psq.ENV_TIMEOUT, "0")
    held = psq.try_acquire_slot(clean_env, 1)
    with pytest.raises(pytest.UsageError, match="排队超过"):
        psq.pytest_configure(SimpleNamespace(getoption=lambda *_a, **_k: False))  # type: ignore[arg-type]
    assert psq._held is None
    held.release()  # type: ignore[union-attr]


def test_load_settings_from_env(tmp_path: Path) -> None:
    env = {
        psq.ENV_SLOT_DIR: str(tmp_path),
        psq.ENV_SLOTS: "5",
        psq.ENV_WORKERS: "2",
        psq.ENV_TIMEOUT: "30",
        psq.ENV_POLL: "0.5",
    }
    s = psq.load_settings(env)
    assert (s.slot_dir, s.slots, s.workers, s.timeout, s.poll) == (tmp_path, 5, 2, 30.0, 0.5)
    d = psq.load_settings({"LOCALAPPDATA": str(tmp_path), "HOME": str(tmp_path)})
    assert (d.slots, d.workers, d.timeout) == (1, 4, 7200.0)
    assert d.slot_dir.name == "amane-pytest-slots"
    assert "amane" + os.sep + "pytest-slots" not in str(d.slot_dir).lower()
    bad = psq.load_settings({psq.ENV_SLOTS: "x", psq.ENV_WORKERS: "0"})
    assert (bad.slots, bad.workers) == (1, 1)


_HOLDER = textwrap.dedent(
    """
    import sys, time
    from pathlib import Path
    from tests import pytest_slot_queue as psq
    h = psq.try_acquire_slot(Path(sys.argv[1]), int(sys.argv[2]))
    print("held" if h else "none", flush=True)
    time.sleep(float(sys.argv[3]))
    """
)


def _spawn_holder(slot_dir: Path, slots: int, seconds: float) -> subprocess.Popen[str]:
    proc = subprocess.Popen(
        [sys.executable, "-c", _HOLDER, str(slot_dir), str(slots), str(seconds)],
        cwd=REPO_ROOT,
        stdout=subprocess.PIPE,
        text=True,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    assert proc.stdout is not None
    assert proc.stdout.readline().strip() == "held"
    return proc


def test_cross_process_lock_and_release_on_kill(clean_env: Path) -> None:
    proc = _spawn_holder(clean_env, 1, 60)
    try:
        assert psq.try_acquire_slot(clean_env, 1) is None  # 另一个进程持有
    finally:
        proc.kill()
        proc.wait()
    # 进程被杀后锁由操作系统释放, 不留死锁 (Windows 上释放可能晚几百毫秒)
    handle = None
    for _ in range(100):
        handle = psq.try_acquire_slot(clean_env, 1)
        if handle is not None:
            break
        time.sleep(0.1)
    assert handle is not None
    handle.release()


def test_lower_priority_reaches_child_processes() -> None:
    show = (
        "import ctypes; k = ctypes.WinDLL('kernel32'); k.GetCurrentProcess.restype = ctypes.c_void_p; "
        "print(k.GetPriorityClass(ctypes.c_void_p(k.GetCurrentProcess())))"
        if sys.platform == "win32"
        else "import os; print(os.nice(0))"
    )
    code = (
        "import subprocess, sys; from tests.pytest_slot_queue import lower_priority; lower_priority(); "
        f"subprocess.run([sys.executable, '-c', {show!r}], check=True)"
    )
    before = 0 if sys.platform == "win32" else os.nice(0)
    res = subprocess.run(
        [sys.executable, "-c", code],
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
        check=True,
        timeout=60,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    assert int(res.stdout) == (0x4000 if sys.platform == "win32" else min(before + 5, 19))


def _run_pytest(
    tmp_path: Path, slot_dir: Path, *args: str, env_extra: dict[str, str] | None = None
) -> subprocess.CompletedProcess[str]:
    proj = tmp_path / "proj"
    proj.mkdir(exist_ok=True)
    (proj / "test_a.py").write_text("def test_a():\n    assert True\n")
    env = {k: v for k, v in os.environ.items() if k not in ("CI", "GITHUB_ACTIONS", "PYTEST_XDIST_WORKER")}
    env = {k: v for k, v in env.items() if not k.startswith("AMANE_PYTEST_")}
    env.update(
        PYTHONPATH=str(REPO_ROOT),
        PYTHONIOENCODING="utf-8",
        PYTEST_DISABLE_PLUGIN_AUTOLOAD="",
        **{psq.ENV_SLOT_DIR: str(slot_dir)},
        **(env_extra or {}),
    )
    env.pop("PYTEST_DISABLE_PLUGIN_AUTOLOAD")
    return subprocess.run(
        [sys.executable, "-m", "pytest", "-p", "tests.pytest_slot_queue", "-p", "no:cacheprovider", *args],
        cwd=proj,
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=120,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )


def test_end_to_end_rewrites_n_and_runs(tmp_path: Path, clean_env: Path) -> None:
    res = _run_pytest(tmp_path, clean_env, "-n", "logical", "-q")
    assert res.returncode == 0, res.stdout + res.stderr
    assert "-n logical 已改为 -n 4" in res.stderr
    assert "4 workers" in res.stdout or "gw3" in res.stdout or "1 passed" in res.stdout
    # 退出后名额已还
    handles = [psq.try_acquire_slot(clean_env, 3) for _ in range(3)]
    assert all(handles)
    for h in handles:
        h.release()  # type: ignore[union-attr]


def test_end_to_end_queues_then_runs_and_times_out(tmp_path: Path, clean_env: Path) -> None:
    holders = [_spawn_holder(clean_env, 1, 60)]
    try:
        res = _run_pytest(tmp_path, clean_env, "-q", env_extra={psq.ENV_TIMEOUT: "1", psq.ENV_POLL: "0.2"})
        assert res.returncode != 0
        assert "排队中: 前面还有 1 组在跑" in res.stderr
        assert "排队超过 1 秒" in res.stderr
        # 逃生开关不排队
        res = _run_pytest(tmp_path, clean_env, "-q", env_extra={psq.ENV_NO_QUEUE: "1", psq.ENV_TIMEOUT: "1"})
        assert res.returncode == 0, res.stdout + res.stderr
        # CI 不排队也不改 -n
        res = _run_pytest(tmp_path, clean_env, "-q", "-n", "2", env_extra={"CI": "true"})
        assert res.returncode == 0, res.stdout + res.stderr
        assert "排队" not in res.stderr
    finally:
        for p in holders:
            p.kill()
            p.wait()
    res = _run_pytest(tmp_path, clean_env, "-q")
    assert res.returncode == 0, res.stdout + res.stderr


def test_slot_held_marker_set_and_cleared(clean_env: Path) -> None:
    config = SimpleNamespace(getoption=lambda *_a, **_k: False)
    psq.pytest_configure(config)  # type: ignore[arg-type]
    assert os.environ[psq.ENV_SLOT_HELD] == str(os.getpid())
    psq.pytest_unconfigure(config)  # type: ignore[arg-type]
    assert psq.ENV_SLOT_HELD not in os.environ


def test_marker_not_set_without_slot(clean_env: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    config = SimpleNamespace(getoption=lambda *_a, **_k: False)
    monkeypatch.setenv("CI", "1")
    psq.pytest_configure(config)  # type: ignore[arg-type]
    monkeypatch.delenv("CI")
    monkeypatch.setenv(psq.ENV_NO_QUEUE, "1")
    psq.pytest_configure(config)  # type: ignore[arg-type]
    monkeypatch.delenv(psq.ENV_NO_QUEUE)
    monkeypatch.setenv("PYTEST_XDIST_WORKER", "gw0")
    psq.pytest_configure(config)  # type: ignore[arg-type]
    monkeypatch.delenv("PYTEST_XDIST_WORKER")
    psq.pytest_configure(SimpleNamespace(getoption=lambda *_a, **_k: True))  # type: ignore[arg-type]  # collect-only
    assert psq.ENV_SLOT_HELD not in os.environ
    assert psq._held is None


def test_nested_pytest_does_not_block_when_slots_full(tmp_path: Path, clean_env: Path) -> None:
    """名额全满 (其中一个就是父进程自己): 带标记的嵌套 pytest 不排队, -n 照常改写."""
    holders = [psq.try_acquire_slot(clean_env, 3) for _ in range(3)]
    try:
        res = _run_pytest(
            tmp_path,
            clean_env,
            "-q",
            "-n",
            "logical",
            env_extra={psq.ENV_SLOT_HELD: str(os.getpid()), psq.ENV_TIMEOUT: "1", psq.ENV_POLL: "0.2"},
        )
        assert res.returncode == 0, res.stdout + res.stderr
        assert "排队中" not in res.stderr
        assert "-n logical 已改为 -n 4" in res.stderr
    finally:
        for h in holders:
            h.release()  # type: ignore[union-attr]


# ---- 临时目录 ----


def test_temproot_is_our_own_directory_unless_ci_or_already_chosen(tmp_path: Path) -> None:
    env: dict[str, str] = {}
    root = psq.set_temproot(env, basetemp=None, system_tmp=str(tmp_path))
    assert root is not None
    assert root == tmp_path / "amane-pytest" and root.is_dir()
    assert env == {psq.ENV_TEMPROOT: str(root)}
    assert psq.set_temproot(env, basetemp=None, system_tmp=str(tmp_path)) is None  # 嵌套 pytest 继承到的
    for given, basetemp in (({"CI": "true"}, None), ({"GITHUB_ACTIONS": "true"}, None), ({}, "x")):
        untouched = dict(given)
        assert psq.set_temproot(given, basetemp=basetemp, system_tmp=str(tmp_path)) is None
        assert given == untouched


def test_pid_alive() -> None:
    assert psq.pid_alive(os.getpid())
    proc = subprocess.Popen([sys.executable, "-c", "pass"], creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    proc.wait()
    assert not psq.pid_alive(proc.pid)


def test_only_runs_whose_master_is_gone_are_removed(tmp_path: Path) -> None:
    user = tmp_path / "pytest-of-x"
    for name, lock in (
        ("pytest-1", "111"),
        ("pytest-2", "222"),
        ("pytest-3", None),
        ("garbage-a", "111"),
        ("other", "111"),
    ):
        run = user / name / "sub"
        run.mkdir(parents=True)
        (run / "f").write_text("x")
        if name in ("pytest-1", "garbage-a"):  # 只读文件只放在会被删的里面, 别让它留在临时目录里
            (run / "f").chmod(0o400)
        if lock is not None:
            (user / name / ".lock").write_text(lock)
    assert psq.remove_dead_runs(tmp_path, alive=lambda pid: pid == 222) == 2
    assert sorted(p.name for p in user.iterdir()) == ["other", "pytest-2", "pytest-3"]


def test_end_to_end_temp_dirs_do_not_pile_up(tmp_path: Path, clean_env: Path) -> None:
    system_tmp = tmp_path / "systmp"
    stale = system_tmp / "amane-pytest" / "pytest-of-x" / "pytest-7"
    stale.mkdir(parents=True)
    proc = subprocess.Popen([sys.executable, "-c", "pass"], creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    proc.wait()
    (stale / ".lock").write_text(str(proc.pid))
    proj = tmp_path / "proj"
    proj.mkdir()
    (proj / "test_tmp.py").write_text(
        "import os\ndef test_a(tmp_path):\n    assert os.environ['PYTEST_DEBUG_TEMPROOT'] in str(tmp_path.resolve())\n"
    )
    env = {k: v for k, v in os.environ.items() if k not in ("CI", "GITHUB_ACTIONS", psq.ENV_TEMPROOT)}
    env = {k: v for k, v in env.items() if not k.startswith(("AMANE_PYTEST_", "PYTEST_XDIST"))}
    env.update(PYTHONPATH=str(REPO_ROOT), PYTHONIOENCODING="utf-8", TEMP=str(system_tmp), TMP=str(system_tmp))
    env.update(TMPDIR=str(system_tmp), **{psq.ENV_SLOT_DIR: str(clean_env)})
    res = subprocess.run(
        [sys.executable, "-m", "pytest", "-p", "tests.pytest_slot_queue", "-p", "no:cacheprovider", "-q", "-n", "2"],
        cwd=proj,
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=120,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    assert res.returncode == 0, res.stdout + res.stderr
    assert not stale.exists()
