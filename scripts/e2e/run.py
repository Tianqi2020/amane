"""(fork) 跑浏览器测试 (web/e2e/): 断开外网后启动 Playwright, 其余参数原样传给它. 入口是 ``just e2e``.

合成数据起的后端也会自己探测网络、排后台任务, 必须断网跑; 断网用 Linux 的网络命名空间 (见 ``offline.py``), 所以只支持 Linux.
"""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]


def main() -> int:
    if not sys.platform.startswith("linux"):
        raise SystemExit("浏览器测试只能在 Linux 上跑: 断开外网要用 unshare. 其它系统看 CI 的结果")
    unshare, pnpm = shutil.which("unshare"), shutil.which("pnpm")
    if unshare is None or pnpm is None:
        raise SystemExit("缺少 unshare (util-linux) 或 pnpm")
    command = [
        *(unshare, "--user", "--map-root-user", "--net", sys.executable, str(ROOT / "scripts/e2e/offline.py"), "--"),
        *(pnpm, "exec", "playwright", "test", *sys.argv[1:]),
    ]
    return subprocess.run(command, cwd=ROOT / "web", env=os.environ, check=False).returncode


if __name__ == "__main__":
    raise SystemExit(main())
