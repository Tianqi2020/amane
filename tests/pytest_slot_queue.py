"""pytest 插件: 全机测试排队与并行数上限.

本机常有多个线程 / 子代理同时跑 pytest, 有人用 `-n logical` 把 CPU 占满, 大家都变慢甚至互相超时.
本插件由根目录 `conftest.py` 的 `pytest_plugins` 加载, 在本仓库里只要跑 pytest (`pytest` / `uv run pytest` /
`python -m pytest` / `just test`) 就生效, 不靠口头约定:

- 每组测试最多 `AMANE_PYTEST_WORKERS` (默认 4) 个 xdist 进程; `-n auto` / `-n logical` / 更大的 `-n` 一律改成 4.
  不传 `-n` 或 `-n 0` 的不改, 但同样占名额.
- 全机最多 `AMANE_PYTEST_SLOTS` (默认 3) 组同时跑: 名额是锁目录里的 N 个文件锁 (Windows 用 `msvcrt.locking`,
  posix 用 `fcntl.flock`), 进程退出或崩溃时由操作系统释放, 不会留下死锁. 抢不到就排队, 定时重试并打印中文提示.
- 只有 xdist 主控进程 (或不开 xdist 的单进程) 抢名额, worker 不抢.
- 拿到名额后在环境变量 `AMANE_PYTEST_SLOT_HELD` 记下自己的 pid, 子进程 (嵌套 pytest) 继承后不再排队 (`-n` 照常改写).
- 拿到名额前把自己降到低优先级, 之后起的 worker 与子进程跟着低 (Windows 上子进程继承「低于正常」及以下的优先级,
  posix 继承 nice 值): 电脑忙时让给别的程序.
- CI (`CI` / `GITHUB_ACTIONS`) 与 `AMANE_PYTEST_NO_QUEUE=1` 不排队、不改 `-n`、不降优先级.

另管临时目录 (CI 之外): pytest 的临时目录放到系统临时目录下自己的根 `amane-pytest`, 不和别的项目混在一起; 保留几轮由 pyproject 的
`tmp_path_retention_*` 决定; 被强行结束的那一轮由下一次启动清掉.
"""

from __future__ import annotations

import atexit
import contextlib
import ctypes
import os
import sys
import tempfile
import time
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Final

import pytest
from _pytest.pathlib import rm_rf

if sys.platform == "win32":
    import msvcrt
else:
    import fcntl

if TYPE_CHECKING:
    from collections.abc import Callable, Mapping, MutableMapping
    from typing import TextIO

ENV_NO_QUEUE: Final = "AMANE_PYTEST_NO_QUEUE"
ENV_SLOT_DIR: Final = "AMANE_PYTEST_SLOT_DIR"
ENV_SLOTS: Final = "AMANE_PYTEST_SLOTS"
ENV_WORKERS: Final = "AMANE_PYTEST_WORKERS"
ENV_TIMEOUT: Final = "AMANE_PYTEST_QUEUE_TIMEOUT"
ENV_POLL: Final = "AMANE_PYTEST_QUEUE_POLL"
ENV_SLOT_HELD: Final = "AMANE_PYTEST_SLOT_HELD"  # 内部标记: 拿到名额的进程设为自己的 pid, 子进程继承后不再排队

DEFAULT_SLOTS: Final = 3
DEFAULT_WORKERS: Final = 4
DEFAULT_TIMEOUT: Final = 7200.0
DEFAULT_POLL: Final = 3.0
_INFO_OFFSET: Final = 16  # 锁只占第 0 字节; 持有者信息写在其后, 排队的一方可以读到
_PREFIX: Final = "[amane 测试排队]"
ENV_TEMPROOT: Final = "PYTEST_DEBUG_TEMPROOT"  # pytest 自己认的变量: 临时目录建在它下面
TEMPROOT_NAME: Final = "amane-pytest"


@dataclass(frozen=True)
class Settings:
    slot_dir: Path
    slots: int
    workers: int
    timeout: float
    poll: float


def _truthy(value: str | None) -> bool:
    return value is not None and value.strip().lower() not in ("", "0", "false", "no")


def _num(env: Mapping[str, str], key: str, default: float, *, minimum: float) -> float:
    try:
        return max(minimum, float(env[key]))
    except KeyError, ValueError:
        return default


def default_slot_dir(env: Mapping[str, str]) -> Path:
    """所有线程都一样的位置: 系统临时目录下的 ``amane-pytest-slots``.

    不放 %LOCALAPPDATA%\\Amane: 那是正式版的数据目录 (Windows 不分大小写), 测试的东西不混进去.
    本机可用 ``AMANE_PYTEST_SLOT_DIR`` 统一指到项目的临时目录.
    """
    del env
    return Path(tempfile.gettempdir()) / "amane-pytest-slots"


def load_settings(env: Mapping[str, str] | None = None) -> Settings:
    env = os.environ if env is None else env
    slot_dir = env.get(ENV_SLOT_DIR)
    return Settings(
        slot_dir=Path(slot_dir) if slot_dir else default_slot_dir(env),
        slots=int(_num(env, ENV_SLOTS, DEFAULT_SLOTS, minimum=1)),
        workers=int(_num(env, ENV_WORKERS, DEFAULT_WORKERS, minimum=1)),
        timeout=_num(env, ENV_TIMEOUT, DEFAULT_TIMEOUT, minimum=0),
        poll=_num(env, ENV_POLL, DEFAULT_POLL, minimum=0.01),
    )


def queue_disabled(env: Mapping[str, str] | None = None) -> bool:
    """CI 与逃生开关: 不排队、不改 -n."""
    env = os.environ if env is None else env
    return _truthy(env.get(ENV_NO_QUEUE)) or _truthy(env.get("CI")) or _truthy(env.get("GITHUB_ACTIONS"))


def is_xdist_worker(config: pytest.Config | None = None) -> bool:
    return "PYTEST_XDIST_WORKER" in os.environ or (config is not None and hasattr(config, "workerinput"))


# ---- 文件锁 ----


def _lock_fd(fd: int) -> bool:
    os.lseek(fd, 0, os.SEEK_SET)
    try:
        if sys.platform == "win32":
            msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
        else:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        return False
    return True


def _unlock_fd(fd: int) -> None:
    with contextlib.suppress(OSError):
        os.lseek(fd, 0, os.SEEK_SET)
        if sys.platform == "win32":
            msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
        else:
            fcntl.flock(fd, fcntl.LOCK_UN)


def slot_path(slot_dir: Path, index: int) -> Path:
    return slot_dir / f"slot-{index}.lock"


class SlotHandle:
    def __init__(self, fd: int, index: int) -> None:
        self._fd: int | None = fd
        self.index = index

    def release(self) -> None:
        fd, self._fd = self._fd, None
        if fd is None:
            return
        _unlock_fd(fd)
        with contextlib.suppress(OSError):
            os.close(fd)


def try_acquire_slot(slot_dir: Path, slots: int) -> SlotHandle | None:
    """依次尝试每个槽位文件, 抢到返回句柄, 全满返回 None. 锁跟随文件描述符: 进程结束由操作系统释放."""
    slot_dir.mkdir(parents=True, exist_ok=True)
    for index in range(slots):
        fd = os.open(slot_path(slot_dir, index), os.O_RDWR | os.O_CREAT, 0o666)
        if _lock_fd(fd):
            info = f"pid={os.getpid()} cmd={' '.join(sys.argv)[:200]}".encode()
            with contextlib.suppress(OSError):
                os.lseek(fd, _INFO_OFFSET, os.SEEK_SET)
                os.ftruncate(fd, _INFO_OFFSET)
                os.write(fd, info)
            return SlotHandle(fd, index)
        os.close(fd)
    return None


def _holders(slot_dir: Path, slots: int) -> list[str]:
    out: list[str] = []
    for index in range(slots):
        try:
            with slot_path(slot_dir, index).open("rb") as f:
                f.seek(_INFO_OFFSET)
                text = f.read(256).decode(errors="replace").strip()
        except OSError:
            continue
        if text:
            out.append(text.split(" cmd=")[0])
    return out


class QueueTimeoutError(RuntimeError):
    pass


def acquire_slot(
    settings: Settings,
    *,
    out: TextIO | None = None,
    sleep: Callable[[float], None] | None = None,
    monotonic: Callable[[], float] | None = None,
) -> SlotHandle:
    """抢一个名额, 抢不到就排队重试; 超过最长等待时间抛 `QueueTimeoutError`."""
    out = out or sys.__stderr__ or sys.stderr
    sleep = sleep or time.sleep
    monotonic = monotonic or time.monotonic
    t0 = monotonic()
    last_note: float | None = None
    while True:
        handle = try_acquire_slot(settings.slot_dir, settings.slots)
        waited = monotonic() - t0
        if handle is not None:
            if last_note is not None:
                print(
                    f"{_PREFIX} 已拿到名额 {handle.index + 1}/{settings.slots}, 共排队 {waited:.0f} 秒",
                    file=out,
                    flush=True,
                )
            return handle
        if waited >= settings.timeout:
            raise QueueTimeoutError(
                f"测试排队超过 {settings.timeout:.0f} 秒仍未拿到名额 (锁目录 {settings.slot_dir}); "
                f"可调 {ENV_TIMEOUT}, 排查问题时可设 {ENV_NO_QUEUE}=1 跳过排队"
            )
        if last_note is None or waited - last_note >= max(settings.poll, 15.0):
            holders = "; ".join(_holders(settings.slot_dir, settings.slots))
            print(
                f"{_PREFIX} 排队中: 前面还有 {settings.slots} 组在跑 (名额已满), 已等 {waited:.0f} 秒"
                + (f" [{holders}]" if holders else ""),
                file=out,
                flush=True,
            )
            last_note = waited
        sleep(settings.poll)


# ---- 优先级 ----

_BELOW_NORMAL: Final = 0x4000  # BELOW_NORMAL_PRIORITY_CLASS
_IDLE: Final = 0x40  # IDLE_PRIORITY_CLASS
_NICE: Final = 10


def lower_priority() -> None:
    """把本进程降到低优先级; 已经更低的不动, 改不了就算了 (不影响测试)."""
    if sys.platform == "win32":
        kernel32 = ctypes.WinDLL("kernel32")
        kernel32.GetCurrentProcess.restype = ctypes.c_void_p
        me = ctypes.c_void_p(kernel32.GetCurrentProcess())
        if kernel32.GetPriorityClass(me) not in (_BELOW_NORMAL, _IDLE):
            kernel32.SetPriorityClass(me, _BELOW_NORMAL)
    else:
        with contextlib.suppress(OSError):
            os.nice(max(0, _NICE - os.nice(0)))


# ---- -n 改写 ----


def clamp_numprocesses(value: object, max_workers: int) -> tuple[object, bool]:
    """`auto` / `logical` / 超过上限的整数改成上限; 返回 (新值, 是否改过)."""
    if value in ("auto", "logical"):
        return max_workers, True
    if isinstance(value, int) and not isinstance(value, bool) and value > max_workers:
        return max_workers, True
    return value, False


# ---- 临时目录 ----


def set_temproot(env: MutableMapping[str, str], *, basetemp: object, system_tmp: str) -> Path | None:
    """把 pytest 的临时目录根指到 ``<系统临时目录>/amane-pytest`` 并返回它; CI、给了 ``--basetemp`` 或已经设过根时不动 (返回 None).

    嵌套 pytest 继承到父进程设的值, 走「已经设过」这条."""
    if _truthy(env.get("CI")) or _truthy(env.get("GITHUB_ACTIONS")) or basetemp is not None or env.get(ENV_TEMPROOT):
        return None
    root = Path(system_tmp) / TEMPROOT_NAME
    root.mkdir(parents=True, exist_ok=True)
    env[ENV_TEMPROOT] = str(root)
    return root


def pid_alive(pid: int) -> bool:
    """进程还在不在; 查不清 (没权限等) 按在."""
    if sys.platform == "win32":  # 不能用 os.kill(pid, 0): Windows 上 0 是 CTRL_C_EVENT
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel32.OpenProcess.restype = ctypes.c_void_p
        handle = kernel32.OpenProcess(0x1000, False, pid)  # PROCESS_QUERY_LIMITED_INFORMATION
        if not handle:
            return ctypes.get_last_error() != 87  # ERROR_INVALID_PARAMETER = 没有这个进程
        code = ctypes.c_ulong()
        ok = kernel32.GetExitCodeProcess(ctypes.c_void_p(handle), ctypes.byref(code))
        kernel32.CloseHandle(ctypes.c_void_p(handle))
        return not ok or code.value == 259  # STILL_ACTIVE
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except OSError:
        return True
    return True


def remove_dead_runs(root: Path, alive: Callable[[int], bool] = pid_alive) -> int:
    """删掉 ``root`` 里主控进程已经不在的那些轮次; 返回删了几个.

    pytest 在每轮的目录里放 ``.lock`` (内容是主控 pid), 正常结束时删掉; 被强行结束的会留下, pytest 要等 3 天才认作过期.
    没有 ``.lock`` 的归 pytest 自己清 (刚建、还没来得及写锁的也是这种, 不能碰)."""
    removed = 0
    for run in [*root.glob("pytest-of-*/pytest-*"), *root.glob("pytest-of-*/garbage-*")]:
        if run.is_symlink() or run.is_junction():
            continue
        try:
            pid = int((run / ".lock").read_text(encoding="ascii"))
        except OSError, ValueError:
            continue
        if pid <= 0 or alive(pid):
            continue
        with contextlib.suppress(OSError):
            rm_rf(run)
            removed += 1
    return removed


# ---- pytest 钩子 ----

_held: SlotHandle | None = None


def _release_held() -> None:
    global _held
    handle, _held = _held, None
    if handle is not None:
        handle.release()
        if os.environ.get(ENV_SLOT_HELD) == str(os.getpid()):
            del os.environ[ENV_SLOT_HELD]


def _rewrite_numprocesses(config: pytest.Config) -> None:
    if queue_disabled() or is_xdist_worker(config):
        return
    option = config.option
    if not hasattr(option, "numprocesses"):
        return
    settings = load_settings()
    new, changed = clamp_numprocesses(option.numprocesses, settings.workers)
    if changed:
        print(
            f"{_PREFIX} -n {option.numprocesses} 已改为 -n {new} "
            f"(全机每组固定最多 {settings.workers} 个进程, 防止互相抢满 CPU)",
            file=sys.__stderr__ or sys.stderr,
            flush=True,
        )
        option.numprocesses = new


@pytest.hookimpl(wrapper=True, tryfirst=True)
def pytest_cmdline_main(config: pytest.Config):
    # 必须赶在 xdist 自己的 pytest_cmdline_main 把 auto / logical 展开成进程数之前改写.
    # 用 hook wrapper: 不论本插件与 xdist 谁先注册 (`-p` 加载的先于 xdist), wrapper 都在所有普通实现之前运行.
    _rewrite_numprocesses(config)
    return (yield)


def pytest_configure(config: pytest.Config) -> None:
    global _held
    if not is_xdist_worker(config):  # worker 用主控传下来的 --basetemp
        root = set_temproot(
            os.environ,
            basetemp=getattr(getattr(config, "option", None), "basetemp", None),
            system_tmp=tempfile.gettempdir(),
        )
        if root is not None:
            remove_dead_runs(root)
    if queue_disabled() or is_xdist_worker(config) or _held is not None:
        return
    if os.environ.get(ENV_SLOT_HELD):
        return  # 祖先进程已持有名额 (嵌套 pytest): 再排队会和父进程互相等死
    if config.getoption("collectonly", False):
        return  # 只收集不跑, 不占名额
    lower_priority()  # 赶在 xdist 起 worker 之前, 它们才会跟着低
    try:
        _held = acquire_slot(load_settings())
    except QueueTimeoutError as exc:
        raise pytest.UsageError(str(exc)) from exc
    os.environ[ENV_SLOT_HELD] = str(os.getpid())
    atexit.register(_release_held)


def pytest_unconfigure(config: pytest.Config) -> None:
    if not is_xdist_worker(config):
        _release_held()
