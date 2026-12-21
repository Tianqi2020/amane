"""(fork) 在只有回环网卡的网络命名空间里执行一条命令, 浏览器测试用它把后端与外网隔开.

合成数据起的后端在启动时会排重算等任务、网络检测页会探测各站; 测试里这些请求必须连不出去.
任务类型已在测试配置里全部留队, 这一层再兜住不经任务的探测与后台请求.

    unshare --user --map-root-user --net python3 scripts/e2e/offline.py -- <命令> [参数...]

新命名空间里的回环网卡默认是关着的, 这里先打开它 (后端与浏览器走 127.0.0.1), 再 exec 目标命令.
只用标准库, 不依赖 iproute2.
"""

from __future__ import annotations

import fcntl
import os
import socket
import struct
import sys

SIOCGIFFLAGS = 0x8913
SIOCSIFFLAGS = 0x8914
IFF_UP = 0x1


def bring_loopback_up() -> None:
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
        request = struct.pack("16sH", b"lo", 0)
        flags = struct.unpack("16sH", fcntl.ioctl(sock, SIOCGIFFLAGS, request)[:18])[1]
        fcntl.ioctl(sock, SIOCSIFFLAGS, struct.pack("16sH", b"lo", flags | IFF_UP))


def main() -> int:
    args = sys.argv[1:]
    if args[:1] == ["--"]:
        args = args[1:]
    if not args:
        raise SystemExit("用法: offline.py -- <命令> [参数...]")
    bring_loopback_up()
    os.execvp(args[0], args)


if __name__ == "__main__":
    raise SystemExit(main())
