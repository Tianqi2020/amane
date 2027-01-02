"""(fork) camoufox / patchright 是可选依赖 (pyproject 的 browser), Docker 镜像不装: 没装时应用也要能导入 (导出 OpenAPI 就是这样起的)."""

import subprocess
import sys

BLOCK = """
import sys
for name in ("camoufox", "camoufox.async_api", "patchright", "patchright.async_api"):
    sys.modules[name] = None
from amane.api.app import create_app
import amane.forum.launcher
print("ok")
"""


def test_app_imports_without_the_browser_extra() -> None:
    done = subprocess.run([sys.executable, "-c", BLOCK], capture_output=True, text=True, timeout=120, check=False)
    assert done.returncode == 0, done.stderr[-2000:]
    assert done.stdout.strip().endswith("ok")
