"""(fork, Q615) 启动失败时往 stderr 打一行固定前缀的原因, 托盘取它显示 (``winapp/Program.cs``)."""

import sys
from typing import Final

PREFIX: Final = "amane-startup-error:"
_MAX = 500


def report(reason: str) -> None:
    """多行压成一行并截断; 没有 stderr (无控制台) 时不做事."""
    if sys.stderr is None:  # pyright: ignore[reportUnnecessaryComparison]  # pythonw 下为 None
        return
    line = " ".join(reason.split())
    if len(line) > _MAX:
        line = f"{line[:_MAX]}…"
    sys.stderr.write(f"ERROR {PREFIX} {line}\n")
    sys.stderr.flush()
