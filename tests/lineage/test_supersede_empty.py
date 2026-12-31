"""``record_judgment`` 在「这次没有任何译文 / 取值」时必须取代旧行: ``NOT IN (NULL)`` 一行也取代不了的回归."""

from __future__ import annotations

from pathlib import Path

import pytest
import pytest_asyncio

from amane.lineage import append_only as ao
from amane.lineage.store import TRANSLATIONS, VALUES, LineageStore

JUDGMENT = {"number": "AAA-001", "variant": "", "metadata_id": 1}


def _tr(field: str) -> dict[str, object]:
    return {"field": field, "item_index": 0, "output": "译", "input_sha256": "i", "model": "m"}


def _val(field: str) -> dict[str, object]:
    return {"field": field, "item_index": 0, "value": "v", "value_hash": "h", "origin": "site", "source_key": "dmm"}


@pytest_asyncio.fixture
async def store(tmp_path: Path):
    s = LineageStore(tmp_path / "lineage.db")
    yield s
    await s.close()


async def _current(store: LineageStore, table: str) -> set[str]:
    conn = await store.connection()
    return {r["field"] for r in await ao.current_rows(conn, table, {"number": "AAA-001"})}


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("second_translations", "keep", "expected"),
    [
        ([], [], set()),  # 这次一条译文也没有: 旧的全部被取代
        ([], ["plot"], {"plot"}),  # 范围外保持原值的字段留着
        ([_tr("title")], [], {"title"}),  # 新译文取代旧的, 没有译文的字段取代掉
    ],
)
async def test_translations_without_any_new_row_supersede_the_old_ones(
    store: LineageStore, second_translations: list[dict[str, object]], keep: list[str], expected: set[str]
) -> None:
    await store.record_judgment(
        JUDGMENT, [], [_val("title")], source="scrape", translations=[_tr("title"), _tr("plot")]
    )
    assert await _current(store, TRANSLATIONS) == {"title", "plot"}
    await store.record_judgment(
        JUDGMENT, [], [_val("title")], source="scrape", translations=second_translations, keep_translation_fields=keep
    )
    assert await _current(store, TRANSLATIONS) == expected


@pytest.mark.asyncio
async def test_values_that_became_empty_are_superseded(store: LineageStore) -> None:
    await store.record_judgment(JUDGMENT, [], [_val("title"), _val("plot")], source="scrape")
    assert await _current(store, VALUES) == {"title", "plot"}
    await store.record_judgment(JUDGMENT, [], [], source="scrape")  # 这次什么字段都没有取到
    assert await _current(store, VALUES) == set()


@pytest.mark.asyncio
async def test_translation_batch_falls_back_to_per_item_and_skips_the_bad_one(store: LineageStore) -> None:
    """一页里有一项写不进去 (值绑定不了): 整批回滚后逐项重写, 坏的那项返回 None, 其余照写."""
    good = {"item_index": 0, "output": "译", "output_sha256": "o", "model": "m"}
    bad = {"item_index": 0, "output": object(), "output_sha256": "o", "model": "m"}  # 绑定不了的值
    items = [
        ("AAA-001", "", "title", [good], None),
        ("AAA-002", "", "title", [bad], None),
        ("AAA-003", "", "plot", [good], "多条候选"),
    ]
    assert await store.record_translation_batch(items, source="backfill") == [1, None, 1]
    conn = await store.connection()
    done = {(r["number"], r["field"]) for r in await ao.current_rows(conn, TRANSLATIONS, {})}
    assert done == {("AAA-001", "title"), ("AAA-003", "plot")}
    assert await store.record_translation_batch(items[:1], source="backfill") == [0]  # 已记录: 幂等
