"""第二层现行译文记录的只读查询 (原文没变就沿用库里译文的依据)."""

from __future__ import annotations

from pathlib import Path

import pytest

from amane.lineage.store import LineageStore


@pytest.mark.asyncio
async def test_current_translations_returns_the_films_current_rows_only(tmp_path: Path) -> None:
    store = LineageStore(tmp_path / "lineage.db")
    row = {"input_sha256": "abc", "output": "译文", "model": "m", "translated_at": "2026-12-01T00:00:00+00:00"}
    await store.record_translations("AAA-001", "", "plot", [row], source="test")
    await store.record_translations("BBB-002", "", "plot", [{**row, "input_sha256": "zzz"}], source="test")
    got = await store.current_translations("AAA-001", "")
    assert [(r["field"], r["input_sha256"], r["output"]) for r in got] == [("plot", "abc", "译文")]
    assert await store.current_translations("NONE-000", "") == []
    await store.close()
