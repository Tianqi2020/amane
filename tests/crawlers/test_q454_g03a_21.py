"""G03a-21: 同片商 ±60 天里超过 400 行时, 发行在参照行之后的另起番号版次仍应找到.

前提: 大片商 120 天内的商品行超过 400 (参照行之前的就有 450 行); 特典版在参照行之后 20 天发行. 用内存 sqlite 跑同一条 SQL.
真实镜像库里大片商的行数没核实."""

from __future__ import annotations

from datetime import date, timedelta
from typing import Any

import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine

from amane.crawlers.r18dev import sibling_fill
from amane.crawlers.r18dev.edition_lookup import _OTHER_NUMBER_WINDOW

RELEASED = date(2025, 6, 1)
TITLE = "山あいの宿で過ごした夏の三日間を追いかけた長編記録"


class _Repo:
    def __init__(self, session: AsyncSession) -> None:
        self.session = session

    async def _actresses(self, content_id: str) -> list[Any]:
        return [type("P", (), {"id": 1})()]


@pytest.mark.asyncio
async def test_later_edition_is_not_cut_off_by_the_row_limit() -> None:
    assert _OTHER_NUMBER_WINDOW == sibling_fill._WINDOW
    engine = create_async_engine("sqlite+aiosqlite://")
    insert = text("INSERT INTO derived_video VALUES (:content_id, 'digital', :title_ja, 1, 1, 1, :release_date)")
    rows = [
        {
            "content_id": f"old{i:05}",
            "title_ja": f"別の作品 {i}",
            "release_date": (RELEASED - timedelta(days=30)).isoformat(),
        }
        for i in range(450)
    ]
    rows.append(
        {
            "content_id": "special1",
            "title_ja": TITLE + "特典版",
            "release_date": (RELEASED + timedelta(days=20)).isoformat(),
        }
    )
    try:
        async with AsyncSession(engine) as session:
            await session.execute(
                text(
                    "CREATE TABLE derived_video (content_id TEXT, service_code TEXT, title_ja TEXT, maker_id INT, "
                    "label_id INT, series_id INT, release_date TEXT)"
                )
            )
            await session.execute(insert, rows)
            main = {"content_id": "main0001", "maker_id": 1, "release_date": RELEASED, "title_ja": TITLE}
            found = await sibling_fill._other_number_rows(_Repo(session), main)  # type: ignore[arg-type]
    finally:
        await engine.dispose()
    assert [r["content_id"] for r in found] == ["special1"]
