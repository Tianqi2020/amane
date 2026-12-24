"""影片字段的翻译在第二层逐部留痕: 与判定同一个事务、只记最终落库的译文、步骤标 ``translated:<模型>:<提示词>``."""

from __future__ import annotations

from collections.abc import AsyncGenerator
from datetime import UTC, datetime
from pathlib import Path

import pytest
import pytest_asyncio

from amane.enums import Language, MetadataField
from amane.lineage import append_only as ao
from amane.lineage.recorder import build_translation_rows, build_values, record_scrape, translation_marks
from amane.lineage.store import TRANSLATIONS, VALUES, LineageStore, payload_sha256
from amane.llm.translation_log import TranslationEvent
from tests.lineage.test_recorder_trace import _meta, _raw, _result

AT = datetime(2026, 12, 16, 9, 0, tzinfo=UTC)


@pytest_asyncio.fixture
async def store(tmp_path: Path) -> AsyncGenerator[LineageStore]:
    s = LineageStore(tmp_path / "lineage.db")
    yield s
    await s.close()


def _event(field: MetadataField, output: str, *, model: str = "sakura", cache_hit: bool = False) -> TranslationEvent:
    return TranslationEvent(
        field=field,
        target=Language.ZH_CN,
        input_sha256="i" * 64,
        prompt_sha256="abcdef012345" + "0" * 52,
        model=model,
        model_basis="observed",
        output=output,
        cache_hit=cache_hit,
        translated_at=AT,
    )


def test_only_the_value_that_ended_up_in_the_library_is_recorded() -> None:
    raw = _raw()
    meta = _meta(raw, title="好标题", tags=["译标签", "原样"])
    events = [
        _event(MetadataField.TITLE, "好标题"),
        _event(MetadataField.TITLE, "没被采用的译文"),  # 库里不是它: 不记
        _event(MetadataField.TAGS, "译标签"),
        _event(MetadataField.PLOT, "简介译文"),  # meta.plot 为空: 不记
    ]
    rows = build_translation_rows(events, meta, {"title": "siteA"}, raw, task_id=9)
    assert [(r["field"], r["item_index"], r["output"]) for r in rows] == [("tags", 0, "译标签"), ("title", 0, "好标题")]
    title = rows[1]
    assert (title["source_key"], title["payload_sha256"]) == ("siteA", payload_sha256(raw["siteA"]))
    assert (title["model"], title["cache_hit"], title["translated_at"], title["task_id"]) == (
        "sakura",
        0,
        AT.isoformat(),
        9,
    )
    assert title["prompt_sha256"].startswith("abcdef012345") and len(title["output_sha256"]) == 64
    assert rows[0]["source_key"] is None and rows[0]["payload_sha256"] is None  # 没有 field_sources 就不编造


@pytest.mark.parametrize(
    ("field", "output", "stored"),
    [
        (MetadataField.PLOT, "她&amp;他。", "她&他。"),
        (MetadataField.PLOT, "第一句。\u3000第二句。", "第一句。 第二句。"),
        (MetadataField.PLOT, "剧情。\n特集はこちら！", "剧情。"),
        (MetadataField.PLOT, "特集はこちら！", None),  # 清理后什么也不剩: 库里没有简介, 不记
        (MetadataField.TITLE, "她&amp;他", "她&他"),
        (MetadataField.TAGS, "S&amp;M", "S&M"),
    ],
)
def test_translation_is_recorded_when_only_the_cleanup_before_saving_changed_it(
    field: MetadataField, output: str, stored: str | None
) -> None:
    raw = _raw()
    meta = _meta(raw)
    setattr(meta, str(field), [stored] if field is MetadataField.TAGS else stored)
    event = _event(field, output)
    rows = build_translation_rows([event], meta, {}, raw, task_id=1)
    assert [r["output"] for r in rows] == ([] if stored is None else [output])
    if stored is not None:
        assert (str(field), stored) in translation_marks([event])


def test_values_steps_replace_processed_with_the_translation_mark() -> None:
    raw = _raw()
    meta = _meta(raw, title="好标题")
    marks = translation_marks([_event(MetadataField.TITLE, "好标题")])
    assert marks == {("title", "好标题"): "translated:sakura:abcdef012345"}
    plain = {r["field"]: r for r in build_values(meta, {"title": "siteA"}, raw, task_id=None)}
    assert "processed" in (plain["title"]["steps"] or "")
    marked = {r["field"]: r for r in build_values(meta, {"title": "siteA"}, raw, task_id=None, translated=marks)}
    assert "processed" not in (marked["title"]["steps"] or "")
    assert "translated:sakura:abcdef012345" in marked["title"]["steps"]
    assert "translated" not in (marked["runtime"]["steps"] or "")


@pytest.mark.asyncio
async def test_records_are_written_with_the_judgment_and_replaced_per_field(store: LineageStore) -> None:
    raw = _raw()
    meta = _meta(raw, title="好标题", tags=["译标签"])
    events = [_event(MetadataField.TITLE, "好标题"), _event(MetadataField.TAGS, "译标签", cache_hit=True)]
    result = _result()
    first = await record_scrape(
        store,
        meta=meta,
        result=result,
        snapshots=raw,
        task_id=1,
        media_file_id=None,
        file_duration=None,
        translations=events,
    )
    conn = await store.connection()
    rows = await ao.current_rows(conn, TRANSLATIONS, {"number": "ABC-001"})
    assert {(r["field"], r["judgment_id"], r["cache_hit"]) for r in rows} == {("title", first, 0), ("tags", first, 1)}
    steps = {r["field"]: r["steps"] for r in await ao.current_rows(conn, VALUES, {"number": "ABC-001"})}
    assert "translated:sakura:abcdef012345" in steps["title"]

    # 第二次: 标题不再是译文 (没有对应事件), 它的译文记录标为被取代; 标签仍有
    second = await record_scrape(
        store,
        meta=meta,
        result=result,
        snapshots=raw,
        task_id=2,
        media_file_id=None,
        file_duration=None,
        translations=[_event(MetadataField.TAGS, "译标签")],
    )
    current = await ao.current_rows(conn, TRANSLATIONS, {"number": "ABC-001"})
    assert [(r["field"], r["judgment_id"]) for r in current] == [("tags", second)]
    history = await ao.history_rows(conn, TRANSLATIONS)
    assert len(history) == 3  # 取代不删行

    # 按部分重刮里范围外的字段不动: 保留标签的译文记录
    meta.field_sources = {"tags": "siteA"}
    third = await record_scrape(
        store,
        meta=meta,
        result=result,
        snapshots=raw,
        task_id=3,
        media_file_id=None,
        file_duration=None,
        translations=[],
        keep_fields=["tags"],
    )
    current = await ao.current_rows(conn, TRANSLATIONS, {"number": "ABC-001"})
    assert [(r["field"], r["judgment_id"]) for r in current] == [("tags", second)] and third > second


@pytest.mark.asyncio
async def test_a_failing_translation_row_rolls_back_the_whole_judgment(store: LineageStore) -> None:
    raw = _raw()
    meta = _meta(raw, title="好标题")
    judgment = {"metadata_id": 1, "number": "ABC-001", "variant": ""}
    bad = [{"field": None, "item_index": 0}]  # field 是 NOT NULL: 写译文记录时失败
    with pytest.raises(Exception, match="NOT NULL"):
        await store.record_judgment(judgment, [], [], source="scrape", translations=bad)
    conn = await store.connection()
    assert await ao.history_rows(conn, "identity_judgments") == []  # 判定没留下
    assert await ao.history_rows(conn, TRANSLATIONS) == []
    assert meta.number == "ABC-001"
