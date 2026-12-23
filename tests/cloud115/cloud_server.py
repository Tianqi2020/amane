"""本机上的假 115 云下载服务: 交任务、任务列表、配额与取消. 按真接口核对过; 配额用完与链接不对的应答按 p115client 的说明写."""

from __future__ import annotations

import json
import re
import threading
from collections.abc import Callable
from contextlib import contextmanager
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import TYPE_CHECKING, Any
from urllib.parse import parse_qs, urlsplit

from .transfer_server import Fake115

if TYPE_CHECKING:
    from collections.abc import Iterator


@dataclass
class FakeCloud:
    drive: Callable[[str, str], str]
    """任务下完时调用: (任务名, 目标文件夹 id) → 下好的那一项的 id."""
    crypto: Fake115 = field(default_factory=Fake115)
    tasks: list[dict[str, Any]] = field(default_factory=list)
    """新的在前."""
    quota: int = 1500
    used: int = 0
    page_size: int = 2
    seeded: set[str] = field(default_factory=set)
    """有人做种的 ``info_hash``: 每查一次列表涨一截, 到 100 为止."""
    step: float = 50.0
    single: bool = False
    """下好的是单个文件: 这时 ``file_id`` 是所在文件夹, 只有 ``delete_file_id`` 是那个文件."""
    fail: dict[str, tuple[int, dict[str, Any]]] = field(default_factory=dict)
    """动作 → (HTTP 状态, 应答), 一直这样返回."""
    actions: list[str] = field(default_factory=list)
    delete_flags: list[str] = field(default_factory=list)

    def add(self, fields: dict[str, str]) -> dict[str, Any]:
        urls = [fields[key] for key in sorted(fields) if key.startswith("url[")]
        results = [self._add_one(url, fields["wp_path_id"]) for url in urls]
        if len(results) == 1 and not results[0]["state"]:
            return {key: value for key, value in results[0].items() if key not in ("info_hash", "url")}
        return {"state": True, "errno": 0, "errcode": 0, "result": results}

    def seal(self, reply: dict[str, Any]) -> dict[str, Any]:
        """只交一条而没收下时, 原因写在最外层, 不加密."""
        return {"state": True, "data": self.crypto.seal_response(reply)} if reply["state"] else reply

    def _add_one(self, url: str, folder: str) -> dict[str, Any]:
        found = re.search(r"btih:([0-9a-f]{40})", url)
        if found is None:
            return {"state": False, "errno": 10004, "errcode": 10004, "error_msg": "链接不对", "url": url}
        info_hash = found[1]
        if any(task["info_hash"] == info_hash for task in self.tasks):
            text = "任务已存在"
            return {"state": False, "errcode": 10008, "error_msg": text, "info_hash": info_hash, "url": url}
        if self.used >= self.quota:
            return {"state": False, "errcode": 10010, "error_msg": "配额用完了", "url": url}
        self.used += 1
        task = {"info_hash": info_hash, "name": f"任务{info_hash[:4]}", "status": 1, "percentDone": 0, "size": 129}
        self.tasks.insert(0, {**task, "url": url, "wp_path_id": folder, "file_id": "", "add_time": 1766400000})
        return {"state": True, "errcode": 0, "info_hash": info_hash, "url": url}

    def page(self, number: int) -> dict[str, Any]:
        if number == 1:
            for task in self.tasks:
                if task["info_hash"] in self.seeded and task["status"] == 1:
                    task["percentDone"] = min(task["percentDone"] + self.step, 100)
                    if task["percentDone"] == 100:
                        task["status"] = 2
                        task["delete_file_id"] = self.drive(task["name"], task["wp_path_id"])
                        task["file_id"] = task["wp_path_id"] if self.single else task["delete_file_id"]
        start = (number - 1) * self.page_size
        pages = max((len(self.tasks) + self.page_size - 1) // self.page_size, 1)
        return {"state": True, "page_count": pages, "tasks": self.tasks[start : start + self.page_size]}

    def remove(self, form: dict[str, str]) -> dict[str, Any]:
        gone = {value for key, value in form.items() if key.startswith("hash[")}
        self.delete_flags.append(form["flag"])
        self.tasks = [task for task in self.tasks if task["info_hash"] not in gone]
        return {"state": True}


def _handler(fake: FakeCloud) -> type[BaseHTTPRequestHandler]:
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: Any) -> None:
            pass

        def _reply(self, body: dict[str, Any], status: int = 200) -> None:
            content = json.dumps(body).encode()
            self.send_response(status)
            self.send_header("Content-Length", str(len(content)))
            self.end_headers()
            self.wfile.write(content)

        def _answer(self, action: str, make: Callable[[], dict[str, Any]]) -> None:
            fake.actions.append(action)
            if action in fake.fail:
                status, body = fake.fail[action]
                self._reply(body, status)
                return
            self._reply(make())

        def _form(self) -> dict[str, str]:
            text = self.rfile.read(int(self.headers["Content-Length"])).decode()
            return {key: values[0] for key, values in parse_qs(text).items()}

        def do_GET(self) -> None:
            query = {key: values[0] for key, values in parse_qs(urlsplit(self.path).query).items()}
            if query["ac"] == "get_quota_info":
                body = {"state": True, "quota": fake.quota - fake.used, "total": fake.quota}
                self._answer("quota", lambda: body)
            else:
                assert query["ac"] == "task_lists"
                self._answer("list", lambda: fake.page(int(query["page"])))

        def do_POST(self) -> None:
            url = urlsplit(self.path)
            if url.path == "/lixianssp/":
                assert "115wangpan_android" in self.headers["User-Agent"]
                fields = fake.crypto.open_request(self._form()["data"])
                assert fields["ac"] == "add_task_urls"
                self._answer("add", lambda: fake.seal(fake.add(fields)))
            else:
                assert parse_qs(url.query)["ac"] == ["task_del"]
                form = self._form()
                self._answer("cancel", lambda: fake.remove(form))

    return Handler


@contextmanager
def serve_cloud(fake: FakeCloud) -> Iterator[str]:
    server = ThreadingHTTPServer(("127.0.0.1", 0), _handler(fake))
    server.daemon_threads = True
    thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{server.server_address[1]}"
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)
