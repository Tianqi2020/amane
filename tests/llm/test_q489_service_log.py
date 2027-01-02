"""Q489 (翻译服务部分): 打包版起的翻译服务, 日志经按大小轮转的转写进程, 不再直接追加进文件."""

import base64
import re
import sys
from typing import TYPE_CHECKING

import pytest

from amane.llm import service_process

if TYPE_CHECKING:
    from pathlib import Path


@pytest.mark.parametrize("frozen", [False, True])
def test_q489_spawned_service_log_is_rotated(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, frozen: bool) -> None:
    monkeypatch.setattr(sys, "frozen", frozen, raising=False)
    script = service_process.build_windows_spawn_script(["svc"], {}, tmp_path / "s.log", None)
    encoded = re.search(r"CommandLine = \(Restore '([^']+)'\)", script)
    assert encoded is not None
    line = base64.b64decode(encoded[1]).decode("utf-16-le")
    assert " | " in line and ">>" not in line
    assert ("--log-relay" if frozen else "log_relay.py") in line
