"""(fork) 类别判定第二轮的证据 (样例影片与同片标签) 不含暂停的片."""

from __future__ import annotations

from typing import TYPE_CHECKING

import pytest

from amane.db.holds import HoldReason
from amane.db.repos import HoldEntry

if TYPE_CHECKING:
    from amane.db.repository import Repository


@pytest.mark.asyncio
async def test_genre_evidence_leaves_held_films_out(repo: Repository) -> None:
    await repo.upsert_metadata(number="ZZT-901", title="held title", tags=["甲", "仅暂停片有"])
    await repo.upsert_metadata(number="ZZT-902", title="free title", tags=["甲", "公开标签"])
    await repo.add_processing_holds([HoldEntry("ZZT-901", HoldReason.OTHER)], initialize=True)

    evidence = (await repo.genre_evidence(["甲"]))["甲"]

    assert evidence.sample_films == ["ZZT-902 free title"]
    assert evidence.co_tags == ["公开标签"]
