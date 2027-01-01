"""(fork) 同一数据目录只许一个进程启动."""

import os
import subprocess
import sys
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

import pytest

from amane.app import instance_lock
from amane.app.bootstrap import start_app

# 不经 amane 直接锁文件: 守的是「锁的是哪个文件、用的什么系统锁」
_HOLDER = """
import os, sys
fd = os.open(sys.argv[1], os.O_RDWR | os.O_CREAT)
if sys.platform == "win32":
    import msvcrt
    msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
else:
    import fcntl
    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
print("held", flush=True)
sys.stdin.read()
"""


@contextmanager
def _other_instance(data_dir: Path) -> Iterator[None]:
    data_dir.mkdir(parents=True, exist_ok=True)
    holder = subprocess.Popen(
        [sys.executable, "-c", _HOLDER, str(data_dir / ".amane.lock")],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        text=True,
    )
    try:
        assert holder.stdout is not None and holder.stdout.readline().strip() == "held"
        yield
    finally:
        holder.communicate(timeout=30)


@pytest.fixture
def data_dir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setenv("AMANE_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("AMANE_LOG_DIR", str(tmp_path / "logs"))
    return tmp_path / "data"


@pytest.mark.asyncio(loop_scope="function")
async def test_second_instance_quits_before_anything_runs_and_can_start_later(data_dir: Path) -> None:
    with _other_instance(data_dir):
        with pytest.raises(RuntimeError, match="另一个 Amane 实例"):
            await start_app()
        assert not (data_dir / "amane.db").exists()  # 库都没建: worker 与启动补算都没起
        assert [p.name for p in data_dir.iterdir()] == [".amane.lock"]  # 设置文件也没写

    session = await start_app()
    again = await start_app()  # 同一进程内重复启动不算冲突
    await again.aclose()
    await session.aclose()
    with _other_instance(data_dir):  # 关掉之后锁放掉了
        pass


def test_lock_released_a_moment_later_is_still_taken(data_dir: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    real, calls = instance_lock._lock, []

    def busy_twice(fd: int) -> None:
        calls.append(fd)
        if len(calls) < 3:
            raise OSError("locked")
        real(fd)

    monkeypatch.setattr(instance_lock, "_lock", busy_twice)
    instance_lock.acquire(data_dir).release()
    assert len(calls) == 3


def test_server_entry_exits_nonzero_and_names_the_reason(data_dir: Path) -> None:
    """正式版的入口 ``amane.server.main``: 退出码是启动失败码, stderr 有托盘读的原因行."""
    with _other_instance(data_dir):
        done = subprocess.run(
            [sys.executable, "-m", "amane.server"],
            env={**os.environ, "AMANE_HOST": "127.0.0.1", "AMANE_PORT": "0", "PYTHONUTF8": "1"},
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=120,
        )
    assert done.returncode == 4
    assert "amane-startup-error:" in done.stderr and "另一个 Amane 实例" in done.stderr
    assert not (data_dir / "amane.db").exists()
