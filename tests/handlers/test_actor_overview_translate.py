"""ACTOR_OVERVIEW_TRANSLATE: 演员简介翻译; 原文 (第一层) 与译文 (第二层) 分层, ``Actor.overview`` 是派生显示值."""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from typing import TYPE_CHECKING
from unittest.mock import AsyncMock

import pytest

from amane.config import ActorScrapingConfig, HotSettings
from amane.crawlers.actor import ActorFetcher, ActorMetadata
from amane.db.models import ActorOverviewFilter, FacetKind, OverviewTranslationStatus, TaskType
from amane.db.repo_types import ActorBrowseParams
from amane.enums import ActorField, ActorGender, Language, MetadataField, SiteName
from amane.handlers import ActorOverviewTranslateHandler, ActorOverviewTranslatePayload, ActorScrapeHandler
from amane.handlers.actor_overview_translate import overview_translate_followups
from amane.handlers.models import ActorScrapePayload
from amane.llm.failures import TranslationFailureKind, record_failure

if TYPE_CHECKING:
    from amane.db.repository import Repository

pytestmark = pytest.mark.asyncio

JA = "さつき恵奈は日本のAV女優。千葉県出身。2018年にデビューした。"
ZH = "皋月惠奈是日本AV女优。千叶县出身。2018年出道。"


class FakeTranslator:
    def __init__(self, table: dict[str, str] | None = None, *, fail: bool = False, digest: str = "d1") -> None:
        self.table = table or {JA: ZH}
        self.fail = fail
        self.digest = digest
        self.calls: list[tuple[str, bool]] = []

    async def translate(self, text: str, target: Language, field: MetadataField, *, use_cache: bool = True):
        raise AssertionError("演员简介不走影片字段")

    def overview_prompt_digest(self, target: Language) -> str:
        return self.digest

    async def translate_overview(self, text: str, target: Language, *, use_cache: bool = True) -> str | None:
        self.calls.append((text, use_cache))
        if self.fail:
            record_failure(MetadataField.PLOT, TranslationFailureKind.TIMEOUT)
            return None
        return self.table.get(text)


def _hot(*, llm: bool = True) -> HotSettings:
    return HotSettings.model_validate(
        {
            "llm": {"enabled": llm, "api_key": "k", "model": "m1", "translate_fields": ["plot"]},
            "scraping": {"field_language": {"plot": "zh_cn"}},
            "actor_scraping": {"profile_sites": ["minnano"], "image_sites": ["gfriends"], "download_images": False},
        }
    )


async def _actor(repo: Repository, name: str, overview: str | None, *, site: str = "wikipedia") -> int:
    await repo.upsert_metadata(number=f"OV-{name}", actors=[name])
    actors, _ = await repo.list_facets(FacetKind.ACTOR)
    actor_id = next(a.id for a in actors if a.name == name)
    actor = await repo.get_actor(actor_id)
    assert actor is not None
    actor.overview = overview
    actor.field_sources = {"overview": site}
    actor.raw = {site: {"overview": overview, "fetched_at": "2026-12-01T00:00:00+00:00"}}
    await repo.save_actor(actor)
    return actor_id


async def _row(repo: Repository, actor_id: int):
    return (await repo.get_overview_translations([actor_id])).get(actor_id)


async def _overview(repo: Repository, actor_id: int) -> str | None:
    actor = await repo.get_actor(actor_id)
    assert actor is not None
    return actor.overview


async def test_japanese_overview_is_translated_and_original_kept(repo: Repository) -> None:
    actor_id = await _actor(repo, "Sat", JA)
    translator = FakeTranslator()
    handler = ActorOverviewTranslateHandler(repo, _hot(), translator)

    res = await handler.handle(ActorOverviewTranslatePayload(actor_ids=[actor_id]))

    assert res.success and res.result is not None
    assert (res.result.translated, res.result.failed, res.result.skipped) == (1, 0, 0)
    assert await _overview(repo, actor_id) == ZH  # 显示值是译文
    row = await _row(repo, actor_id)
    assert row is not None
    assert row.status is OverviewTranslationStatus.OK
    assert row.source_text == JA  # 第一层原文原样保留
    assert (row.source_site, row.source_fetched_at) == ("wikipedia", "2026-12-01T00:00:00+00:00")
    assert (row.model, row.prompt_digest, row.target_lang) == ("m1", "d1", Language.ZH_CN)
    assert row.translated_at is not None and row.attempts == 1


async def test_chinese_overview_is_skipped_untouched(repo: Repository) -> None:
    actor_id = await _actor(repo, "Zh", ZH)
    translator = FakeTranslator()
    handler = ActorOverviewTranslateHandler(repo, _hot(), translator)

    res = await handler.handle(ActorOverviewTranslatePayload(actor_ids=[actor_id]))

    assert res.result is not None and res.result.skipped == 1
    assert translator.calls == []
    assert await _overview(repo, actor_id) == ZH
    row = await _row(repo, actor_id)
    assert row is not None and row.status is OverviewTranslationStatus.SKIPPED


async def test_failure_keeps_original_and_marks_failed(repo: Repository) -> None:
    actor_id = await _actor(repo, "Fail", JA)
    handler = ActorOverviewTranslateHandler(repo, _hot(), FakeTranslator(fail=True))

    res = await handler.handle(ActorOverviewTranslatePayload(actor_ids=[actor_id]))

    assert res.result is not None and res.result.failed == 1
    assert res.result.failures and "timeout" in res.result.failures[0]
    assert await _overview(repo, actor_id) == JA  # 保留原文
    row = await _row(repo, actor_id)
    assert row is not None
    assert row.status is OverviewTranslationStatus.FAILED
    assert row.error_kind == "timeout" and row.translated_text is None and row.source_text == JA
    failed, total = await repo.browse_actors(ActorBrowseParams(overview_translation=ActorOverviewFilter.FAILED))
    assert [i.id for i in failed] == [actor_id] and total == 1


async def test_backfill_only_handles_untranslated_or_failed(repo: Repository) -> None:
    done = await _actor(repo, "Done", JA)
    failed = await _actor(repo, "Retry", "ひなたは女優。東京都出身で多くの作品に出演した。")
    fresh = await _actor(repo, "Fresh", "みずきは女優。大阪府出身で人気がある。")
    chinese = await _actor(repo, "Han", ZH)
    empty = await _actor(repo, "Empty", None)
    translator = FakeTranslator(
        {
            JA: ZH,
            "ひなたは女优。": "x",
            "ひなたは女優。東京都出身で多くの作品に出演した。": "日向是女优。",
            "みずきは女優。大阪府出身で人気がある。": "瑞希是女优。",
        }
    )
    handler = ActorOverviewTranslateHandler(repo, _hot(), translator)
    await handler.handle(ActorOverviewTranslatePayload(actor_ids=[done]))
    bad = ActorOverviewTranslateHandler(repo, _hot(), FakeTranslator(fail=True))
    await bad.handle(ActorOverviewTranslatePayload(actor_ids=[failed]))
    translator.calls.clear()

    pending = await repo.list_overview_translate_candidates()
    assert sorted(pending) == sorted([failed, fresh, chinese])
    assert empty not in pending and done not in pending

    res = await handler.handle(ActorOverviewTranslatePayload())  # 空 = 全部待处理的
    assert res.result is not None
    assert (res.result.requested, res.result.translated, res.result.skipped) == (3, 2, 1)
    assert sorted(t for t, _ in translator.calls) == sorted(
        ["ひなたは女優。東京都出身で多くの作品に出演した。", "みずきは女優。大阪府出身で人気がある。"]
    )
    assert await _overview(repo, done) == ZH  # 翻过的没动
    assert await repo.list_overview_translate_candidates() == []


async def test_force_retranslates_bypassing_cache(repo: Repository) -> None:
    actor_id = await _actor(repo, "Force", JA)
    translator = FakeTranslator()
    handler = ActorOverviewTranslateHandler(repo, _hot(), translator)
    await handler.handle(ActorOverviewTranslatePayload(actor_ids=[actor_id]))
    translator.table = {JA: ZH + "改"}

    res = await handler.handle(ActorOverviewTranslatePayload(actor_ids=[actor_id], force=True))

    assert res.result is not None and res.result.translated == 1
    assert translator.calls[-1] == (JA, False)  # 以记录里的原文重译, 不读缓存
    assert await _overview(repo, actor_id) == ZH + "改"
    row = await _row(repo, actor_id)
    assert row is not None and row.source_text == JA and row.attempts == 2


async def test_rescrape_writing_source_back_reuses_stored_translation(repo: Repository) -> None:
    actor_id = await _actor(repo, "Again", JA)
    translator = FakeTranslator()
    handler = ActorOverviewTranslateHandler(repo, _hot(), translator)
    await handler.handle(ActorOverviewTranslatePayload(actor_ids=[actor_id]))
    # 再次刮削: 站点原文又写进了 overview
    actor = await repo.get_actor(actor_id)
    assert actor is not None
    actor.overview = JA
    await repo.save_actor(actor)
    assert actor_id in await repo.list_overview_translate_candidates()
    translator.calls.clear()

    await handler.handle(ActorOverviewTranslatePayload(actor_ids=[actor_id]))

    assert translator.calls == []  # 沿用已有译文, 不再请求模型
    assert await _overview(repo, actor_id) == ZH


async def test_locked_overview_is_never_touched(repo: Repository) -> None:
    actor_id = await _actor(repo, "Locked", JA)
    await repo.set_actor_locks(actor_id, [ActorField.OVERVIEW])
    translator = FakeTranslator()
    handler = ActorOverviewTranslateHandler(repo, _hot(), translator)

    res = await handler.handle(ActorOverviewTranslatePayload(actor_ids=[actor_id], force=True))

    assert res.result is not None and res.result.requested == 0
    assert translator.calls == [] and await _overview(repo, actor_id) == JA


async def test_translator_unavailable_fails_task(repo: Repository) -> None:
    handler = ActorOverviewTranslateHandler(repo, _hot(llm=False), None)
    res = await handler.handle(ActorOverviewTranslatePayload())
    assert not res.success and res.error


async def test_actor_scrape_queues_translation_followup(repo: Repository) -> None:
    actor_id = await _actor(repo, "Scraped", None)

    class Crawler:
        async def fetch(self, name: str) -> ActorMetadata | None:
            return ActorMetadata(name=name, overview=JA)

    class Factory:
        async def get_actor_crawlers(self, names: Iterable[str]) -> Mapping[str, ActorFetcher]:
            return {n: Crawler() for n in names if n == SiteName.MINNANO}

    hot = _hot()
    hot.actor_scraping = ActorScrapingConfig(profile_sites=[SiteName.MINNANO], image_sites=[], download_images=False)
    actor = await repo.get_actor(actor_id)
    assert actor is not None
    actor.gender = ActorGender.FEMALE
    await repo.save_actor(actor)
    handler = ActorScrapeHandler(repo, Factory(), AsyncMock(), hot, web_client=None)

    res = await handler.handle(ActorScrapePayload(actor_id=actor_id))

    assert res.success
    assert [f.task_type for f in res.followups] == [TaskType.ACTOR_OVERVIEW_TRANSLATE]
    assert res.followups[0].key == f"actor-overview-translate:{actor_id}"
    # 后继跑完就是「新刮的演员自动翻」
    run = ActorOverviewTranslateHandler(repo, hot, FakeTranslator())
    payload = ActorOverviewTranslatePayload.model_validate(res.followups[0].payload)
    await run.handle(payload)
    assert await _overview(repo, actor_id) == ZH


async def test_followup_gating() -> None:
    assert overview_translate_followups(1, ZH, _hot()) == []  # 已是中文
    assert overview_translate_followups(1, None, _hot()) == []
    assert overview_translate_followups(1, JA, _hot(llm=False)) == []
    assert len(overview_translate_followups(1, JA, _hot())) == 1
