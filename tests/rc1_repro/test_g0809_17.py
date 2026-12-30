"""RC1 G0809-17: 经 Claude Code 提问超时时, Windows 上只杀直接子进程, 孙进程占着管道, 超时失效.

前提: ``claude`` 是 ``.cmd`` 包装 (npm 安装就是 cmd -> node), 或设置里填的命令路径是 ``.cmd``. 这里用假的 ``.cmd``,
里面起一个只睡觉的 Python (孙进程, 12 秒后自己退出), 不起真的 Claude Code; 子进程带 ``CREATE_NO_WINDOW`` 不开窗口.
断言: 超时设 1 秒时, 调用在远短于孙进程寿命的时间内返回.
"""

import sys
import time
from pathlib import Path

import pytest

from amane.llm.claude_cli import ClaudeCliClient

pytestmark = pytest.mark.skipif(sys.platform != "win32", reason="Windows 专有行为")


def test_timeout_returns_promptly_when_claude_is_a_cmd_wrapper(tmp_path: Path) -> None:
    sleeper = tmp_path / "sleeper.py"
    sleeper.write_text("import time\ntime.sleep(12)\n", encoding="utf-8")
    wrapper = tmp_path / "claude.cmd"
    wrapper.write_text(f'@echo off\r\n"{sys.executable}" "{sleeper}"\r\n', encoding="mbcs")
    client = ClaudeCliClient(model="sonnet", path=str(wrapper), workdir=str(tmp_path / "work"))

    begun = time.monotonic()
    outcome = client._run(str(wrapper), "system", "user", 1.0)
    took = time.monotonic() - begun

    assert outcome.error is not None and outcome.error.startswith("timeout"), outcome
    assert took < 6, f"超时设 1 秒, 实际 {took:.1f} 秒才返回"
