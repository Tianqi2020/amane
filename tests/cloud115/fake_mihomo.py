"""mihomo 的替身. 线路用 ``<程序> -d <文件夹> -f -`` 起它: 程序换成 Python 时, 后半截就是「运行这个文件夹里的 ``__main__.py``」.

行为看节点地址的末位: ``.1`` 正常, ``.2`` 端口开着但连不通 (由注入的 ``probe`` 判断), ``.3`` 一启动就退出, ``.4`` 连不通且报了错.
"""

from __future__ import annotations

import sys
from dataclasses import dataclass
from pathlib import Path

from amane.net.mihomo_line import WireGuardNode

GOOD, DEAF, BROKEN, COMPLAINING = "192.0.2.1", "192.0.2.2", "192.0.2.3", "192.0.2.4"
PRIVATE_KEY, PUBLIC_KEY = "A" * 43 + "=", "B" * 42 + "A="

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
if node["server"].endswith(".4"):
    print('level=error msg="handshake failed"', node["private-key"], node["server"], flush=True)
print('level=info msg="Initial configuration complete"', flush=True)
listener = socket.create_server(("127.0.0.1", config["mixed-port"]))
while True:
    listener.accept()[0].close()
"""


def node(host: str = GOOD) -> WireGuardNode:
    return WireGuardNode(address="10.0.0.2", private_key=PRIVATE_KEY, public_key=PUBLIC_KEY, host=host, port=51820)


@dataclass(slots=True)
class Mihomo:
    program: Path = Path(sys.executable)

    def install(self, home: Path) -> Path:
        home.mkdir(parents=True, exist_ok=True)
        (home / "__main__.py").write_text(_MAIN, encoding="utf-8")
        return home
