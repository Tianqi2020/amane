"""Ollama 的替身 (本机翻译服务测试用): 在给定端口模拟 ``/api/version``、``/api/ps`` 与 ``/api/tags``, 向标准输出写日志行.

用法: ``python tests/fake_ollama.py PORT [--delay 秒] [--no-listen] [--ignore-term] [--pidfile 路径]``
- ``--delay``: 先睡这么久再开始监听 (模拟模型加载慢).
- ``--no-listen``: 永不监听, 只睡 (模拟启动后一直没响应).
- ``--ignore-term``: 忽略 SIGTERM (模拟温和结束没用).
- ``--pidfile``: 把自己的进程号写进去.
- ``--spawn-child``: 起一个只睡觉的子进程 (Ollama 的 runner 之类), 把它的进程号写进这个文件.
"""

import argparse
import json
import os
import signal
import subprocess
import sys
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

PS = {
    "models": [
        {"name": "fake-model:latest", "size_vram": 8_600_000_000, "expires_at": "2026-12-10T12:00:00+00:00"},
        {"name": "no-vram", "expires_at": 5},
        "garbage",
    ]
}


TAGS = {"models": [{"name": "fake-model:latest"}, {"model": "other:8b"}]}
"""``/api/tags``: 本机已下载、能用的模型 (翻译后端看守据此判断配置的模型在不在)."""


class Handler(BaseHTTPRequestHandler):
    def do_GET(self) -> None:
        if self.path == "/api/version":
            body = {"version": "0.0.0-fake"}
        elif self.path == "/api/ps":
            body = PS
        elif self.path == "/api/tags":
            body = TAGS
        else:
            self.send_response(404)
            self.end_headers()
            return
        data = json.dumps(body).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def log_message(self, format: str, *args: object) -> None:
        return


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("port", type=int)
    parser.add_argument("--delay", type=float, default=0.0)
    parser.add_argument("--no-listen", action="store_true")
    parser.add_argument("--ignore-term", action="store_true")
    parser.add_argument("--pidfile")
    parser.add_argument("--spawn-child")
    args = parser.parse_args()
    if args.pidfile:
        Path(args.pidfile).write_text(str(os.getpid()), encoding="ascii")
    if args.spawn_child:
        child = subprocess.Popen(
            [sys.executable, "-c", "import time; time.sleep(600)"],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        Path(args.spawn_child).write_text(str(child.pid), encoding="ascii")
    if args.ignore_term:
        signal.signal(signal.SIGTERM, signal.SIG_IGN)
    sys.stdout.write(f"fake ollama booting on {args.port}\n")
    sys.stdout.flush()
    time.sleep(args.delay)
    if args.no_listen:
        time.sleep(600)
        return
    server = ThreadingHTTPServer(("127.0.0.1", args.port), Handler)
    sys.stderr.write(f"fake ollama listening on {args.port}\n")
    sys.stderr.flush()
    server.serve_forever()


if __name__ == "__main__":
    main()
