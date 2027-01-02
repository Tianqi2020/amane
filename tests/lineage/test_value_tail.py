"""(fork) 第二层写入与重算的几处: 批量写入抛错要回滚, 单条译文写不进去要报出来, 接替记录带输出哈希, 摘要含快照哈希."""

from __future__ import annotations

import hashlib
from collections.abc import AsyncGenerator
from pathlib import Path

import pytest
import pytest_asyncio

from amane import task_issues
from amane.lineage import append_only as ao
from amane.lineage.recompute import Comparison, candidate_digest
from amane.lineage.store import DISAGREEMENTS, VALUES, LineageStore
from amane.lineage.translation_link import successor_row


def _val(field: str, value: object = "v") -> dict[str, object]:
    return {"field": field, "item_index": 0, "value": value, "value_hash": "h", "origin": "site", "source_key": "dmm"}


@pytest_asyncio.fixture
async def store(tmp_path: Path) -> AsyncGenerator[LineageStore]:
    s = LineageStore(tmp_path / "lineage.db")
    yield s
    await s.close()


async def _count(store: LineageStore, table: str) -> int:
    conn = await store.connection()
    await conn.commit()  # 同一连接上后来的提交: 残留行会跟着落库
    return len(await ao.current_rows(conn, table, {}))


@pytest.mark.asyncio
async def test_a_failed_field_write_leaves_no_rows_behind(store: LineageStore) -> None:
    rows = [_val("title"), _val("plot", object())]  # 第二行绑定不了
    with pytest.raises(Exception, match=r"."):
        await store.record_changes("AAA-001", "", rows, fields=["title", "plot"], source="manual")
    assert await _count(store, VALUES) == 0


@pytest.mark.asyncio
async def test_a_failed_disagreement_write_leaves_no_rows_behind(store: LineageStore) -> None:
    rows = [{"field": "title"}, {"field": "plot", "chosen_source": object()}]
    with pytest.raises(Exception, match=r"."):
        await store.record_disagreements(rows, number="AAA-001")
    assert await _count(store, DISAGREEMENTS) == 0


@pytest.mark.asyncio
async def test_a_single_unwritable_translation_is_reported(
    store: LineageStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    warned: list[str] = []
    monkeypatch.setattr(task_issues, "warn", lambda step, subject, reason, **_: warned.append(subject))
    bad = {"item_index": 0, "output": object(), "model": "m"}
    assert await store.record_translation_batch([("AAA-002", "", "title", [bad], None)], source="backfill") == [None]
    assert warned == ["AAA-002"]


def test_successor_row_hashes_the_current_text() -> None:
    row = successor_row({"output": "旧的译文内容", "output_sha256": "old"}, "完全不同的现行文字")
    assert row["output_sha256"] == hashlib.sha256("完全不同的现行文字".encode()).hexdigest()


def test_candidate_digest_covers_stale_hashes() -> None:
    plain = Comparison(status="differs")
    assert candidate_digest(plain) != candidate_digest(Comparison(status="differs", stale_hashes=["a"]))


@pytest.mark.asyncio
async def test_q400_next_write_after_a_failed_one_commits_only_itself(store: LineageStore) -> None:
    """Q400 (G04c-04): 写入抛错回滚, 后来成功的写入不把残留行带进库."""
    with pytest.raises(Exception, match=r"."):
        await store.record_changes(
            "AAA-009", "", [_val("title"), _val("plot", object())], fields=["title", "plot"], source="manual"
        )
    await store.record_changes("AAA-010", "", [_val("title")], fields=["title"], source="manual")
    assert await _count(store, VALUES) == 1
