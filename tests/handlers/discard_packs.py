"""(fork) 弃置测试里读包的小工具: 用 ``RarTool`` (替身) 解开 ``.data`` / ``.internal``."""

from __future__ import annotations

import tempfile
import threading
from pathlib import Path

from amane.library.rar import RarTool


def read_pack(path: Path, rar: str, password: str = "") -> dict[str, bytes]:
    tool = RarTool(rar, password=password)
    with tempfile.TemporaryDirectory() as temp:
        tool.extract(path, Path(temp), cancel=threading.Event(), timeout=60)
        return {p.name: p.read_bytes() for p in Path(temp).iterdir()}
