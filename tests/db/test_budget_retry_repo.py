"""补抓尝试记录 (``budget_retry_attempts``): 按站 + 番号存次数与下次最早时间."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING

import pytest

if TYPE_CHECKING:
    from amane.db.repository import Repository

pytestmark = pytest.mark.asyncio


async def test_record_counts_up_and_reset_restarts_the_count(repo: Repository) -> None:
    now = datetime.now(UTC)
    later = now + timedelta(hours=2)
    assert await repo.get_budget_retry_state("javlibrary", ["AAA-001"]) == {}
    await repo.record_budget_retry("javlibrary", ["AAA-001", "AAA-002"], next_at=later, now=now)
    await repo.record_budget_retry("javlibrary", ["AAA-001"], next_at=later, now=now)
    state = await repo.get_budget_retry_state("javlibrary", ["AAA-001", "AAA-002", "AAA-003"])
    assert {n: s[0] for n, s in state.items()} == {"AAA-001": 2, "AAA-002": 1}
    assert state["AAA-001"][2] == later
    # 别的站互不影响; reset 清零后重新计
    assert await repo.get_budget_retry_state("javdb", ["AAA-001"]) == {}
    await repo.record_budget_retry("javlibrary", ["AAA-001"], next_at=later, now=now, reset=["AAA-001"])
    assert (await repo.get_budget_retry_state("javlibrary", ["AAA-001"]))["AAA-001"][0] == 1
