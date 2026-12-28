"""译后检查接进演员简介任务、一句话介绍与存量重判. 全部用编的名字与番号."""

from __future__ import annotations

from typing import TYPE_CHECKING
from unittest.mock import AsyncMock

import pytest
import pytest_asyncio

from amane.db.actor_overview import display_overview, display_tagline
from amane.db.models import OverviewTranslationStatus, TaskType
from amane.enums import MetadataField
from amane.handlers import ActorOverviewTranslateHandler, ActorOverviewTranslatePayload, ActorScrapeHandler
from amane.handlers.actor_overview_translate import QUALITY_FAILURES
from amane.handlers.translation_rejudge import REJUDGE_ID, rejudge_translations, relink_translation_records
from amane.lineage.rule_reruns import rerun_rule_ids
from amane.lineage.store import LINEAGE_DB_NAME, TRANSLATIONS, LineageStore
from amane.llm.translator import LATEST_STRATEGY

from .test_actor_overview_translate import FakeTranslator, _actor, _hot, _row, _shown

if TYPE_CHECKING:
    from collections.abc import AsyncIterator
    from pathlib import Path

    from amane.db.repository import Repository

JA = "山田花子は日本の女優。2018年にデビューした。"
FLAWED = "山田花子是日本女演员。后来出道了。"
GOOD = "山田花子是日本女演员。2018年出道。"


@pytest_asyncio.fixture
async def store(tmp_path: Path) -> AsyncIterator[LineageStore]:
    lineage = LineageStore(tmp_path / LINEAGE_DB_NAME)
    yield lineage
    await lineage.close()


async def _run(repo: Repository, translator: FakeTranslator, **payload: object):
    handler = ActorOverviewTranslateHandler(repo, _hot(), translator)
    return await handler.handle(ActorOverviewTranslatePayload.model_validate(payload))


@pytest.mark.asyncio
async def test_flawed_translation_is_used_and_queued_again(repo: Repository) -> None:
    actor_id = await _actor(repo, "甲野一子", JA)  # 名字不在简介里: 在里面的话送翻译前会换成占位符
    outcome = await _run(repo, FakeTranslator({JA: FLAWED}), actor_ids=[actor_id])
    row = await _row(repo, actor_id)
    assert row is not None
    assert (row.status, row.error_kind) == (OverviewTranslationStatus.OK, "quality:year_lost")
    assert await _shown(repo, actor_id) == FLAWED
    [retry] = [f for f in outcome.followups if f.task_type is TaskType.ACTOR_OVERVIEW_TRANSLATE]
    assert retry.payload["retried"] == 1 and retry.payload["keep_taglines"] is True  # 重试只重做简介

    outcome = await _run(repo, FakeTranslator({JA: GOOD}), **retry.payload)
    assert await _shown(repo, actor_id) == GOOD
    assert not [f for f in outcome.followups if f.task_type is TaskType.ACTOR_OVERVIEW_TRANSLATE]


@pytest.mark.asyncio
async def test_worse_retry_keeps_the_better_translation_and_stops_after_three(repo: Repository) -> None:
    actor_id = await _actor(repo, "甲野一子", JA)  # 名字不在简介里: 在里面的话送翻译前会换成占位符
    await _run(repo, FakeTranslator({JA: FLAWED}), actor_ids=[actor_id])
    outcome = await _run(repo, FakeTranslator({JA: "后来出道了。"}), actor_ids=[actor_id], force=True, retried=3)
    assert await _shown(repo, actor_id) == FLAWED
    assert not [f for f in outcome.followups if f.task_type is TaskType.ACTOR_OVERVIEW_TRANSLATE]


@pytest.mark.asyncio
async def test_exhausted_failures_are_not_picked_again(repo: Repository) -> None:
    actor_id = await _actor(repo, "甲野一子", JA)  # 名字不在简介里: 在里面的话送翻译前会换成占位符
    translator = FakeTranslator({JA: "日本の女優。二〇一八年にデビューしたのです。"})
    for _ in range(4):
        await _run(repo, translator, actor_ids=[actor_id])
    assert await repo.list_overview_translate_candidates(actor_ids=[actor_id]) == []
    assert await repo.list_overview_translate_candidates(actor_ids=[actor_id], include_done=True) == [actor_id]


@pytest.mark.asyncio
async def test_japanese_sentence_in_chinese_bio_is_translated(repo: Repository) -> None:
    sentence = "彼女は今も多くの作品で活躍を続けている。"
    text = f"山田花子是日本的演员。{sentence}兴趣是读书。"
    actor_id = await _actor(repo, "山田花子", text, url="https://zh.wikipedia.org/wiki/x")
    await _run(repo, FakeTranslator({sentence: "她至今仍在许多作品中活跃。"}), actor_ids=[actor_id])
    assert await _shown(repo, actor_id) == "山田花子是日本的演员。她至今仍在许多作品中活跃。兴趣是读书。"
    actor = await repo.get_actor(actor_id)
    assert actor is not None and actor.overview == text


@pytest.mark.asyncio
async def test_taglines_are_translated_once_per_wording(repo: Repository) -> None:
    ids = [await _actor(repo, name, None) for name in ("山田花子", "佐藤春子")]
    for actor_id in ids:
        actor = await repo.get_actor(actor_id)
        assert actor is not None
        actor.tagline = "日本の女優"
        await repo.save_actor(actor)
    translator = FakeTranslator({"日本の女優": "日本女演员"})
    await _run(repo, translator)
    assert [text for text, _ in translator.calls] == ["日本の女優"]
    actor = await repo.get_actor(ids[0])
    assert actor is not None
    row = (await repo.tagline_translations([actor.tagline]))["日本の女優"]
    assert display_tagline(actor, row) == "日本女演员"
    assert actor.tagline == "日本の女優"
    assert display_overview(actor, None) is None


async def _film(repo: Repository, number: str, translated: str) -> int:
    source = "新人の会社員は25歳。仕事帰りに先輩の家へ寄った。"
    meta = await repo.upsert_metadata(
        number=number,
        plot=translated,
        field_sources={str(MetadataField.PLOT): "dmm"},
        raw={"dmm": {"plot": source}},
    )
    assert meta.id is not None
    return meta.id


@pytest.mark.asyncio
async def test_rejudge_queues_only_bad_stored_translations(repo: Repository, store: LineageStore) -> None:
    await _film(repo, "AAA-001", "25岁的新人职员。下班顺路去了前辈家。")
    await _film(repo, "AAA-002", "65岁的新人职员。下班顺路去了前辈家。")
    await rejudge_translations(repo, store, _hot())
    tasks = await repo.list_tasks(task_types=[TaskType.SCRAPE])
    assert [t.payload["number"] for t in tasks] == ["AAA-002"]
    assert tasks[0].payload["translation_retry"] == 1
    assert REJUDGE_ID in await rerun_rule_ids(store)
    await rejudge_translations(repo, store, _hot())
    assert len(await repo.list_tasks(task_types=[TaskType.SCRAPE])) == 1


@pytest.mark.asyncio
async def test_broken_translation_record_gets_a_successor(repo: Repository, store: LineageStore) -> None:
    metadata_id = await _film(repo, "AAA-003", "两人在温泉旅馆度过了难忘的一夜。")
    row = {
        "metadata_id": metadata_id,
        "output": "两人在温泉旅馆度过了难忘的一夜。【特典】附赠纪念品。",
        "input_sha256": "x",
    }
    await store.record_translations("AAA-003", "", "plot", [row], source="backfill")
    conn = await store.connection()
    await conn.execute(f"UPDATE {TRANSLATIONS} SET superseded_at = created_at, superseded_by = 0")
    await conn.commit()

    assert await relink_translation_records(repo, store) == 1
    [current] = await store.current_translations("AAA-003", "")
    # 特典附赠句按声明清理认, 与现行文字视为原样: 接替记录照抄原输出
    assert current["output"] == row["output"]
    assert await relink_translation_records(repo, store) == 0


@pytest.mark.asyncio
async def test_scrape_queues_translation_for_a_tagline_only_actor(repo: Repository) -> None:
    actor_id = await _actor(repo, "山田花子", None)
    handler = ActorScrapeHandler(repo, AsyncMock(), AsyncMock(), _hot(), web_client=None)
    assert await handler._followups(actor_id, None) == []
    actor = await repo.get_actor(actor_id)
    assert actor is not None
    actor.tagline = "日本の女優"
    await repo.save_actor(actor)
    assert [f.task_type for f in await handler._followups(actor_id, None)] == [TaskType.ACTOR_OVERVIEW_TRANSLATE]


@pytest.mark.asyncio
async def test_failed_tagline_is_retried_a_limited_number_of_times(repo: Repository) -> None:
    actor_id = await _actor(repo, "山田花子", None)
    actor = await repo.get_actor(actor_id)
    assert actor is not None
    actor.tagline = "日本の女優"
    await repo.save_actor(actor)
    outcome = await _run(repo, FakeTranslator({}), actor_ids=[actor_id])
    [retry] = outcome.followups
    assert (retry.payload["retried"], retry.payload["force"]) == (1, False)
    assert (await _run(repo, FakeTranslator({}), actor_ids=[actor_id], retried=3)).followups == []


_BIO = "春陽 モカ（はるひ モカ）は日本の女優。"
_REWRITTEN = "春阳茉香（春阳 茉香）是日本女演员。"
_RESTORED = "春阳茉香（はるひ モカ）是日本女演员。"


class _FixedTranslator(FakeTranslator):
    async def translate_overview(self, text, target, *, use_cache=True, glossary=()):
        return self.table[_BIO]


@pytest.mark.asyncio
async def test_rewritten_reading_is_restored_after_the_last_retry(repo: Repository) -> None:
    actor_id = await _actor(repo, "甲野一子", _BIO)
    translator = _FixedTranslator({_BIO: _REWRITTEN})
    await _run(repo, translator, actor_ids=[actor_id])
    await _run(repo, translator, actor_ids=[actor_id], force=True, retried=2)
    assert await _shown(repo, actor_id) == _REWRITTEN

    outcome = await _run(repo, translator, actor_ids=[actor_id], force=True, retried=3)
    assert await _shown(repo, actor_id) == _RESTORED
    row = await _row(repo, actor_id)
    assert row is not None and row.error_kind is None
    assert not [f for f in outcome.followups if f.task_type is TaskType.ACTOR_OVERVIEW_TRANSLATE]


@pytest.mark.asyncio
async def test_kept_old_translation_also_gets_the_reading_back(repo: Repository) -> None:
    actor_id = await _actor(repo, "甲野一子", _BIO)
    await _run(repo, _FixedTranslator({_BIO: _REWRITTEN}), actor_ids=[actor_id])
    broken = FakeTranslator(fail=True)
    await _run(repo, broken, actor_ids=[actor_id], force=True, retried=3)
    assert await _shown(repo, actor_id) == _RESTORED


@pytest.mark.asyncio
async def test_new_method_counts_only_after_it_was_really_tried(repo: Repository) -> None:
    """(fork) 不合格的记录: 出了没试过的问法时是候选; 服务连不上的那次不算, 记录原样; 真试过才记下."""
    actor_id = await _actor(repo, "甲野一子", JA)
    bad = FakeTranslator({JA: "日本の女優。二〇一八年にデビューしたのです。"})
    await _run(repo, bad, actor_ids=[actor_id])
    row = await _row(repo, actor_id)
    assert row is not None and row.error_retry == LATEST_STRATEGY  # 刚失败的已经试过现有最新问法
    assert await repo.overview_retry_candidates(QUALITY_FAILURES, LATEST_STRATEGY) == []
    assert await repo.overview_retry_candidates(QUALITY_FAILURES, "newer") == [actor_id]
    assert await repo.overview_retry_candidates(QUALITY_FAILURES, "newer") == [actor_id]  # 只读, 不认领

    await repo.mark_overview_retried(actor_id, source_hash=row.source_hash, strategy="older")
    down = FakeTranslator(fail=True)  # 超时: 没问成
    await _run(repo, down, actor_ids=[actor_id], force=True, retried=1)
    kept = await _row(repo, actor_id)
    assert kept is not None and (kept.error_kind, kept.error_retry) == (row.error_kind, "older")
    assert await repo.overview_retry_candidates(QUALITY_FAILURES, LATEST_STRATEGY) == [actor_id]
