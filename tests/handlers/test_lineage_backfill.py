"""LINEAGE_BACKFILL: 按组字段来源行补快照哈希; 存量译文按缓存补记 (精确匹配、多条候选、幂等)."""

from __future__ import annotations

from pathlib import Path
from typing import TYPE_CHECKING, cast

import pytest
import pytest_asyncio

from amane.db.repository import Repository
from amane.enums import Language, MetadataField
from amane.handlers import LineageBackfillHandler, LineageBackfillPayload
from amane.handlers.models import CastBackfillSummary
from amane.lineage import append_only as ao
from amane.lineage import runtime as lineage_runtime
from amane.lineage.store import JUDGMENTS, TRANSLATIONS, VALUES, VERDICTS, LineageStore
from amane.llm.cache import TranslationCache

if TYPE_CHECKING:
    from amane.lineage.cast_backfill import CastBackfill

ZH = Language.ZH_CN


@pytest_asyncio.fixture
async def lineage(tmp_path: Path):
    store = LineageStore(tmp_path / "lineage.db")
    lineage_runtime.set_store(store)
    yield store
    lineage_runtime.set_store(None)
    await store.close()


async def _judgment(store: LineageStore, number: str, metadata_id: int) -> int:
    return await store.record_judgment(
        {"metadata_id": metadata_id, "number": number, "variant": ""}, [], [], source="scrape"
    )


@pytest.mark.asyncio
async def test_group_rows_get_the_hash_of_their_own_group_verdict_and_it_is_idempotent(
    lineage: LineageStore, repo: Repository
) -> None:
    judgment = await _judgment(lineage, "AAA-001", 1)
    conn = await lineage.connection()
    for site, sha in (("r18dev:jp", "a" * 64), ("r18dev:zh_cn", "b" * 64)):
        await ao.append_row(
            conn,
            VERDICTS,
            {
                "judgment_id": judgment,
                "number": "AAA-001",
                "variant": "",
                "site_key": site,
                "payload_sha256": sha,
                "verdict": "accepted",
            },
            source="scrape",
        )
    for group in ("r18dev:jp", "r18dev:zh_cn"):
        await ao.append_row(
            conn,
            VALUES,
            {
                "judgment_id": judgment,
                "number": "AAA-001",
                "variant": "",
                "field": "external_ids",
                "item_group": group,
                "value": "x",
                "value_hash": "v",
                "origin": "site",
                "source_key": "r18dev",
                "payload_sha256": None,
            },
            source="scrape",
        )
    # 不该动的行: 没有组 / 站名本身 / 已有哈希
    await ao.append_row(
        conn,
        VALUES,
        {
            "judgment_id": judgment,
            "number": "AAA-001",
            "variant": "",
            "field": "title",
            "value": "t",
            "value_hash": "t",
            "origin": "site",
            "source_key": "dmm",
            "payload_sha256": None,
        },
        source="scrape",
    )
    handler = LineageBackfillHandler(repo, None)
    first = await handler.handle(LineageBackfillPayload())
    assert first.success and first.result is not None and first.result.group_sha_filled == 2
    rows = {
        r["item_group"]: r["payload_sha256"]
        for r in await ao.history_rows(conn, VALUES)
        if r["field"] == "external_ids"
    }
    assert rows == {"r18dev:jp": "a" * 64, "r18dev:zh_cn": "b" * 64}
    title = next(r for r in await ao.history_rows(conn, VALUES) if r["field"] == "title")
    assert title["payload_sha256"] is None
    second = await handler.handle(LineageBackfillPayload())
    assert second.result is not None and second.result.group_sha_filled == 0
    async with conn.execute("SELECT name, rows FROM lineage_repairs ORDER BY id") as cur:
        assert [tuple(r) for r in await cur.fetchall()] == [("group_payload_sha", 2), ("group_payload_sha", 0)]
    assert JUDGMENTS  # 判定表存在


@pytest.mark.asyncio
async def test_existing_translations_are_recorded_from_the_cache(
    lineage: LineageStore, repo: Repository, tmp_path: Path
) -> None:
    cache = TranslationCache(tmp_path / "translations.db")
    await cache.put("Hello", ZH, MetadataField.TITLE, "sys", "你好标题", "sakura")
    await cache.put("plot src", ZH, MetadataField.PLOT, "sys", "多来源简介", "model-a")
    await cache.put("plot src", ZH, MetadataField.PLOT, "sys2", "多来源简介", "model-b")  # 同一输出两条候选
    await cache.put("tag src", ZH, MetadataField.TAGS, "sys", "译标签", "sakura")
    meta = await repo.upsert_metadata("AAA-001", title="你好标题", plot="多来源简介", tags=["译标签", "原样标签"])
    other = await repo.upsert_metadata("BBB-002", title="本来就是中文", plot=None, tags=[])
    assert meta.id is not None and other.id is not None
    await _judgment(lineage, "AAA-001", meta.id)

    handler = LineageBackfillHandler(repo, cache)
    result = await handler.handle(LineageBackfillPayload())
    assert result.success and result.result is not None
    r = result.result
    assert (r.translations_matched, r.translations_ambiguous, r.unmatched_fields, r.metadata_scanned) == (3, 1, 1, 2)
    conn = await lineage.connection()
    rows = {(x["field"], x["item_index"]): x for x in await ao.current_rows(conn, TRANSLATIONS, {"number": "AAA-001"})}
    assert set(rows) == {("title", 0), ("plot", 0), ("tags", 0)}
    assert rows[("title", 0)]["model"] == "sakura" and rows[("title", 0)]["cache_hit"] == 1
    assert rows[("title", 0)]["source"] == "backfill" and rows[("title", 0)]["translated_at"] is not None
    assert rows[("plot", 0)]["note"] == "多条候选"
    assert rows[("tags", 0)]["output"] == "译标签"
    assert not await ao.current_rows(conn, TRANSLATIONS, {"number": "BBB-002"})  # 缓存里没有 -> 不编造

    again = await handler.handle(LineageBackfillPayload())
    assert again.result is not None and again.result.translations_matched == 0 and again.result.already_recorded == 3
    assert len(await ao.history_rows(conn, TRANSLATIONS)) == 3
    await cache.close()


@pytest.mark.asyncio
async def test_without_a_lineage_store_the_task_fails_cleanly(repo: Repository) -> None:
    lineage_runtime.set_store(None)
    result = await LineageBackfillHandler(repo, None).handle(LineageBackfillPayload())
    assert result.success is False and result.error


@pytest.mark.asyncio
async def test_candidate_from_the_provenance_model_wins_over_a_newer_one(
    lineage: LineageStore, repo: Repository, tmp_path: Path
) -> None:
    """同一个输出有两条缓存行时, 取这部片刮削来历里记的翻译模型那条 (哪怕另一条译文时间更近)."""
    from amane.db.repos import StageEntry

    cache = TranslationCache(tmp_path / "translations.db")
    await cache.put("src", ZH, MetadataField.TITLE, "sys", "同一个译文", "model-a")
    await cache.put("src", ZH, MetadataField.TITLE, "sys2", "同一个译文", "model-b")  # 后写入: 译文时间更近
    meta = await repo.upsert_metadata("AAA-001", title="同一个译文")
    assert meta.id is not None
    await repo.record_provenance(
        meta.id,
        code_version="x",
        task_id=1,
        stages={"translate": StageEntry(fingerprint="f", values={"llm.model": "model-a"})},
    )
    await _judgment(lineage, "AAA-001", meta.id)
    res = await LineageBackfillHandler(repo, cache).handle(LineageBackfillPayload())
    assert res.result is not None and res.result.translations_matched == 1
    conn = await lineage.connection()
    (row,) = await ao.current_rows(conn, TRANSLATIONS, {"number": "AAA-001"})
    assert row["model"] == "model-a" and row["note"] == "多条候选"
    await cache.close()


@pytest.mark.asyncio
async def test_cast_step_runs_alone_and_is_not_skipped_without_a_translation_cache(
    lineage: LineageStore, repo: Repository
) -> None:
    """(fork, Q336) ``steps`` 只跑指定的步骤; 演员表改动补记不受译文缓存为空影响."""
    ran: list[str] = []

    class FakeCast:
        async def run(self, lineage_path: Path, progress: object = None) -> CastBackfillSummary:
            ran.append(lineage_path.name)
            return CastBackfillSummary(rows_written=2, done=True)

    handler = LineageBackfillHandler(repo, None, cast=cast("CastBackfill", FakeCast()))
    only = await handler.handle(LineageBackfillPayload(steps=["cast"]))
    assert only.success and only.result is not None and only.result.cast is not None
    assert only.result.cast.rows_written == 2 and only.result.group_sha_filled == 0
    every = await handler.handle(LineageBackfillPayload())
    assert every.result is not None and every.result.cast is not None and ran == ["lineage.db", "lineage.db"]
    none = await handler.handle(LineageBackfillPayload(steps=["group_sha"]))
    assert none.result is not None and none.result.cast is None

    bare = await LineageBackfillHandler(repo, None).handle(LineageBackfillPayload(steps=["cast"]))
    assert bare.success is False and bare.error
