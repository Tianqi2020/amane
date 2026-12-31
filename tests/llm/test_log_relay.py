"""(fork) 翻译服务日志: 按大小轮转, 状态查询的访问记录不写."""

import io
import sys
from types import SimpleNamespace
from typing import TYPE_CHECKING

from amane.llm import service_process
from amane.llm.log_relay import noise, relay, run_if_requested

if TYPE_CHECKING:
    from pathlib import Path

    import pytest


def test_rotates_by_size_and_keeps_few(tmp_path: Path) -> None:
    log = tmp_path / "t.log"
    lines = b"".join(b"line %03d\n" % i for i in range(100))
    relay(io.BytesIO(lines), log, max_bytes=90, backups=2)
    kept = sorted(p.name for p in tmp_path.iterdir())
    assert set(kept) <= {"t.log", "t.log.1", "t.log.2"} and "t.log.1" in kept
    assert all(p.stat().st_size <= 100 for p in tmp_path.iterdir())


def test_drops_only_successful_status_polls(tmp_path: Path) -> None:
    ps = b'[GIN] 2026/01/01 - 00:00:00 | 200 |  0s |  127.0.0.1 | GET      "/api/ps"\n'
    failed = ps.replace(b"| 200 |", b"| 500 |")
    chat = b'[GIN] 2026/01/01 - 00:00:00 | 200 |  1s |  127.0.0.1 | POST     "/v1/chat/completions"\n'
    assert noise(ps) and not noise(failed) and not noise(chat)
    log = tmp_path / "t.log"
    relay(io.BytesIO(ps + failed + chat), log)
    assert log.read_bytes() == failed + chat


def test_packaged_build_rotates_through_its_own_executable(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """打包版没有单独的解释器: 翻译服务的日志由主程序带参数再起一个进程转写, 不再 ``>>`` 直写 (Q489③)."""
    monkeypatch.setattr(sys, "frozen", True, raising=False)
    command = service_process._log_relay()
    assert command[1:] == ("--log-relay",)
    line = service_process.build_windows_command_line(["svc"], {}, tmp_path / "s.log", relay=command)
    assert " | " in line and '"--log-relay"' in line and ">>" not in line

    log = tmp_path / "s.log"
    monkeypatch.setattr(sys, "stdin", SimpleNamespace(buffer=io.BytesIO(b"hello\n")))
    assert run_if_requested([command[1], str(log)])
    assert log.read_bytes() == b"hello\n"
    assert not run_if_requested([]) and not run_if_requested(["--log-relay"])
