"""第二层现行译文记录的只读查询 (原文没变就沿用库里译文的依据)."""

from __future__ import annotations

import sqlite3
from pathlib import Path

import pytest

from amane.lineage.store import LineageStore


@pytest.mark.asyncio
async def test_current_translations_returns_the_films_current_rows_only(tmp_path: Path) -> None:
    store = LineageStore(tmp_path / "lineage.db")
    row = {
        "input_sha256": "abc",
        "output": "译文",
        "model": "m",
        "model_basis": "observed",
        "translated_at": "2026-12-01T00:00:00+00:00",
    }
    await store.record_translations("AAA-001", "", "plot", [row], source="test")
    await store.record_translations("BBB-002", "", "plot", [{**row, "input_sha256": "zzz"}], source="test")
    got = await store.current_translations("AAA-001", "")
    assert [(r["field"], r["input_sha256"], r["output"]) for r in got] == [("plot", "abc", "译文")]
    assert [r["model_basis"] for r in got] == ["observed"]  # 译文等级: 原文没变时按它决定缓存译文能不能覆盖库里的
    assert await store.current_translations("NONE-000", "") == []
    await store.close()


@pytest.mark.asyncio
async def test_fallback_from_is_added_to_an_older_database(tmp_path: Path) -> None:
    """(fork) 旧库没有 ``fallback_from`` 列: 打开时补上, 旧行为空."""
    path = tmp_path / "lineage.db"
    row = {"input_sha256": "a", "output": "译文", "model": "spare"}
    store = LineageStore(path)
    await store.record_translations("AAA-001", "", "plot", [row], source="test")
    await store.close()
    conn = sqlite3.connect(path)
    conn.execute("ALTER TABLE translation_records DROP COLUMN fallback_from")
    conn.commit()
    conn.close()
    store = LineageStore(path)
    assert [r["fallback_from"] for r in await store.current_translations("AAA-001", "")] == [None]
    await store.record_translations("AAA-001", "", "title", [{**row, "fallback_from": "main"}], source="test")
    assert [r["fallback_from"] for r in await store.current_translations("AAA-001", "")] == [None, "main"]
    await store.close()


@pytest.mark.asyncio
async def test_rows_written_outside_a_scrape_carry_the_movie_id(tmp_path: Path) -> None:
    """改名 / 手改的字段记录与补记的译文记录: 写行时就带上当前判定的条目 id, 不等下次启动回填."""
    store = LineageStore(tmp_path / "lineage.db")
    try:
        await store.record_judgment({"number": "ABC-001", "variant": "", "metadata_id": 7}, [], [], source="scrape")
        field = {"field": "title", "item_index": 0, "value": '"x"', "value_hash": "h", "origin": "manual"}
        await store.record_changes("ABC-001", "", [field], fields=["title"], source="manual")
        await store.record_translations(
            "ABC-001", "", "plot", [{"input_sha256": "i", "output": "o", "model": "m"}], source="backfill"
        )
        for table in ("field_values", "translation_records"):
            [row] = await store.rows(table, {"number": "ABC-001"})
            assert row["metadata_id"] == 7, table
    finally:
        await store.close()
