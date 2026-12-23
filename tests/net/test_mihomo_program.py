"""mihomo 程序: 下载不到时按线路的错误报. 下载与核对本身见 ``tests/dependencies/test_programs.py``."""

from __future__ import annotations

from typing import TYPE_CHECKING

import pytest

from amane.net.mihomo_line import LineError
from amane.net.mihomo_program import MIHOMO, ensure_mihomo
from tests.dependencies.fakes import Site

if TYPE_CHECKING:
    from pathlib import Path


@pytest.mark.asyncio
async def test_failure_is_a_line_problem(tmp_path: Path) -> None:
    site = Site()
    with pytest.raises(LineError, match=r"下载 mihomo .* 失败 .*github\.com"):
        await ensure_mihomo(tmp_path, fetch=site)
    assert site.asked == [MIHOMO.pinned().url]
