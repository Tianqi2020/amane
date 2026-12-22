from __future__ import annotations

from typing import TYPE_CHECKING

import pytest
import pytest_asyncio

from .fake_mihomo import Mihomo

if TYPE_CHECKING:
    from pathlib import Path

    from amane.db.repository import Repository


@pytest_asyncio.fixture
async def holds_ready(repo: Repository) -> None:
    """「暂停处理」清单已导入, 没有要暂停的: 否则整理清单算不出, 也不执行."""
    await repo.initialize_processing_holds()


@pytest.fixture
def mihomo(tmp_path: Path) -> Mihomo:
    return Mihomo(tmp_path)
