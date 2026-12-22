"""mihomo 的替身. 线路用 ``<程序> -d <文件夹> -f -`` 起它: 程序换成 Python 时, 后半截就是「运行这个文件夹里的 ``__main__.py``」.

行为看节点地址的末位: ``.1`` 正常, ``.2`` 端口开着但连不通 (由注入的 ``probe`` 判断), ``.3`` 一启动就退出.
"""

from __future__ import annotations

import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from collections.abc import Sequence

GOOD, DEAF, BROKEN = "192.0.2.1", "192.0.2.2", "192.0.2.3"
PRIVATE_KEY, PUBLIC_KEY = "FAKE-PRIVATE-KEY=", "FAKE-PUBLIC-KEY="

_MAIN = """
import json, socket, sys, time
from pathlib import Path

config = json.loads(sys.stdin.read())
home = Path(__file__).parent
node = config["proxies"][0]
with (home / "started.jsonl").open("a") as log:
    log.write(json.dumps({"argv": sys.argv[1:], "config": config}) + "\\n")
if node["server"].endswith(".3"):
    print("fatal: bad key", node["private-key"], "for", node["server"], flush=True)
    raise SystemExit(1)
listener = socket.create_server(("127.0.0.1", config["mixed-port"]))
while True:
    listener.accept()[0].close()
"""


def conf(host: str = GOOD, *, drop: Sequence[str] = (), **changes: str) -> str:
    """一份 WireGuard 配置文件. ``drop`` 去掉几项, ``changes`` 改几项的值."""
    interface = {"PrivateKey": PRIVATE_KEY, "Address": "10.0.0.2/16, fd00::2/64", "DNS": "192.0.2.53"}
    peer = {"PublicKey": PUBLIC_KEY, "AllowedIPs": "0.0.0.0/0", "Endpoint": f"{host}:51820"}

    def lines(section: dict[str, str]) -> str:
        return "\n".join(f"{key} = {changes.get(key, value)}" for key, value in section.items() if key not in drop)

    extra = {key: value for key, value in changes.items() if key not in interface and key not in peer}
    return f"[Interface]\n{lines(interface | extra)}\n\n[Peer]\n{lines(peer)}\n"


@dataclass(slots=True)
class Mihomo:
    folder: Path
    program: str = sys.executable
    probed: list[str] = field(default_factory=list)

    def install(self, home: Path) -> Path:
        home.mkdir(parents=True, exist_ok=True)
        (home / "__main__.py").write_text(_MAIN, encoding="utf-8")
        return home

    def node(self, text: str | None = None) -> str:
        path = self.folder / "node.conf"
        path.write_text(conf() if text is None else text, encoding="utf-8")
        return str(path)
