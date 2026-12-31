"""(fork) 本机翻译服务的日志转写: 从标准输入读, 按大小轮转写进日志文件.

Windows 上 ``cmd`` 的 ``>>`` 重定向打开的日志, 运行中既改不了名也截不断 (实测), 只能在写入端轮转.
作为脚本单独运行 (``python -I log_relay.py <日志>``), 只用标准库; 打包版里由主程序带 ``--log-relay <日志>`` 启动. 顺带丢掉状态查询成功的访问记录 (几分钟一次, 没有信息量).
"""

import contextlib
import re
import sys
from collections.abc import Sequence
from pathlib import Path
from typing import BinaryIO

FLAG = "--log-relay"

MAX_BYTES = 50 * 1024 * 1024
BACKUPS = 3
_STATUS_POLL = re.compile(rb'^\[GIN\] .*\| 200 \|.*GET\s+"/api/(?:ps|version|tags)"$')


def noise(line: bytes) -> bool:
    return _STATUS_POLL.match(line.rstrip()) is not None


def rotate(path: Path, backups: int = BACKUPS) -> None:
    """``log`` → ``log.1`` → ``log.2``...; 某一份正被别的程序占着改不了名时这次跳过."""
    try:
        for index in range(backups - 1, 0, -1):
            older = path.with_name(f"{path.name}.{index}")
            if older.exists():
                older.replace(path.with_name(f"{path.name}.{index + 1}"))
        path.replace(path.with_name(f"{path.name}.1"))
    except OSError:
        pass


def relay(source: BinaryIO, path: Path, *, max_bytes: int = MAX_BYTES, backups: int = BACKUPS) -> None:
    """写不进去 (磁盘满等) 时照样读走, 不能让服务卡在管道上."""
    size = 0
    out: BinaryIO | None = None
    for line in iter(source.readline, b""):
        if noise(line):
            continue
        try:
            if out is None:
                size = path.stat().st_size if path.exists() else 0
                if size >= max_bytes:
                    rotate(path, backups)
                    size = path.stat().st_size if path.exists() else 0
                out = path.open("ab")
            out.write(line)
            out.flush()
            size += len(line)
            if size >= max_bytes:
                out.close()
                out = None
        except OSError:
            if out is not None:  # (fork) 不关掉的话磁盘满时每行漏一个句柄
                with contextlib.suppress(OSError):
                    out.close()
            out = None
    if out is not None:
        out.close()


def run_if_requested(args: Sequence[str]) -> bool:
    """打包版的入口: 参数是 ``--log-relay <日志>`` 时转写标准输入直到结束, 返回真; 别的参数不动, 返回假."""
    if len(args) != 2 or args[0] != FLAG:
        return False
    relay(sys.stdin.buffer, Path(args[1]))
    return True


if __name__ == "__main__":
    relay(sys.stdin.buffer, Path(sys.argv[1]))
