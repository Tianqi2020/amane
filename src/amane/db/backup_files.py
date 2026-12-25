"""(fork) 备份旁那些小文件的写法: 先写临时文件并落盘再改名, 断电也不会留下半个文件."""

from __future__ import annotations

import json
import os
from pathlib import Path

from ..utils.replace import replace_with_retry


def write_atomic(path: Path, data: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f"{path.name}.tmp")
    with tmp.open("wb") as handle:
        handle.write(data)
        handle.flush()
        os.fsync(handle.fileno())
    replace_with_retry(tmp, path)


def write_json(path: Path, data: object) -> None:
    write_atomic(path, json.dumps(data, ensure_ascii=False, indent=1).encode("utf-8"))


def append_line(path: Path, record: dict[str, object]) -> None:
    """只追加的记录; 上一行没写完 (断电) 时先另起一行."""
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a+b") as handle:
        if handle.tell() > 0:
            handle.seek(-1, os.SEEK_END)
            if handle.read(1) != b"\n":
                handle.write(b"\n")
        handle.write(json.dumps(record, ensure_ascii=False).encode("utf-8") + b"\n")
        handle.flush()
        os.fsync(handle.fileno())
