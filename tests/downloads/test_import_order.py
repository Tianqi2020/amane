"""``amane.downloads`` 可以最先被导入 (handlers 包反过来用它, 顶层互相导入会成环)."""

import subprocess
import sys

import pytest


@pytest.mark.parametrize("module", ["amane.downloads.service", "amane.downloads.prescrape"])
def test_module_can_be_imported_first(module: str) -> None:
    done = subprocess.run([sys.executable, "-c", f"import {module}"], capture_output=True, text=True, timeout=120)

    assert done.returncode == 0, done.stderr
