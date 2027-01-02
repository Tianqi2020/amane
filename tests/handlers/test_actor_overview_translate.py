"""ACTOR_OVERVIEW_TRANSLATE: 演员简介翻译; 第一层原文 (``Actor.overview``) 不动, 译文是第二层, 显示值由公共函数计算."""

from __future__ import annotations

import asyncio
from collections.abc import Iterable, Mapping, Sequence
from typing import TYPE_CHECKING
from unittest.mock import AsyncMock

import pytest
from pydantic import ValidationError
from pydantic_ai.messages import ModelMessage, ModelResponse, TextPart
from pydantic_ai.models.function import AgentInfo, FunctionModel

from amane import task_outcome
from amane.config import ActorScrapingConfig, HotSettings, MediaServerConfig
from amane.crawlers.actor import ActorFetcher, ActorMetadata
from amane.db.actor_overview import display_overview, overview_source, source_hash, text_language, wiki_language
from amane.db.models import ActorOverviewFilter, FacetKind, OverviewTranslationStatus, TaskType
from amane.db.repo_types import ActorBrowseParams
from amane.enums import ActorField, ActorGender, Language, MetadataField, SiteName
from amane.handlers import ActorOverviewTranslateHandler, ActorOverviewTranslatePayload, ActorScrapeHandler
from amane.handlers.actor_overview_translate import (
    OVERVIEW_TRANSLATE_PRIORITY,
    chinese_variant,
    overview_translate_followups,
    still_source_language,
)
from amane.handlers.models import ActorScrapePayload
from amane.llm.failures import TranslationFailureKind, record_failure
from amane.llm.retry_backoff import actor_overview_backoff
from amane.llm.translator import Backup, LLMTranslator
from amane.scheduler.translation_hold import TranslationHold
from amane.scheduler.worker import DEFAULT_TYPE_CONCURRENCY
from amane.utils.language import is_romanized

if TYPE_CHECKING:
    from amane.db.models import Task
    from amane.db.repository import Repository

JA = "さつき恵奈は日本のAV女優。千葉県出身。2018年にデビューした。"
ZH = "皋月惠奈是日本AV女优。千叶县出身。2018年出道。"
EN = "Ena Satsuki is a Japanese adult video actress born in Chiba Prefecture."
ZH_EN = "皋月惠奈是出生于千叶县的日本AV女优。"
WIKI_JA = "https://ja.wikipedia.org/wiki/x"
WIKI_ZH = "https://zh.wikipedia.org/wiki/x"
FETCHED = "2026-12-01T00:00:00+00:00"


class FakeTranslator:
    model_name = "m-live"

    def __init__(self, table: dict[str, str] | None = None, *, fail: bool = False, digest: str = "d1") -> None:
        self.table = table if table is not None else {JA: ZH, EN: ZH_EN}
        self.fail = fail
        self.digest = digest
        self.calls: list[tuple[str, bool]] = []
        self.raises: Exception | None = None
        self.fail_retry: str | None = None

    async def translate(
        self, text: str, target: Language, field: MetadataField, *, use_cache: bool = True, glossary: Sequence[str] = ()
    ):
        raise AssertionError("演员简介不走影片字段")

    def overview_prompt_digest(self, target: Language, glossary: Sequence[str] = ()) -> str:
        return self.digest

    async def translate_overview(
        self, text: str, target: Language, *, use_cache: bool = True, glossary: Sequence[str] = ()
    ) -> str | None:
        self.calls.append((text, use_cache))
        if self.raises is not None:
            raise self.raises
        if self.fail:
            record_failure(MetadataField.PLOT, TranslationFailureKind.TIMEOUT, retry=self.fail_retry)
            return None
        return self.table.get(text)


def _hot(*, llm: bool = True, push: bool = False) -> HotSettings:
    cfg: dict[str, object] = {
        "llm": {"enabled": llm, "api_key": "k", "model": "m1", "translate_fields": ["plot"]},
        "scraping": {"field_language": {"plot": "zh_cn"}},
        "actor_scraping": {
            "profile_sites": ["minnano"],
            "image_sites": ["gfriends"],
            "download_images": False,
            "auto_push": push,
        },
    }
    if push:
        cfg["media_server"] = {"url": "http://media.local:8096", "api_key": "key"}
    return HotSettings.model_validate(cfg)


async def _actor(
    repo: Repository,
    name: str,
    overview: str | None,
    *,
    site: str = "wikipedia",
    url: str | None = WIKI_JA,
    fetched: str | None = FETCHED,
) -> int:
    await repo.upsert_metadata(number=f"OV-{name}", actors=[name])
    actors, _ = await repo.list_facets(FacetKind.ACTOR)
    actor_id = next(a.id for a in actors if a.name == name)
    actor = await repo.get_actor(actor_id)
    assert actor is not None
    actor.overview = overview
    actor.field_sources = {"overview": site}
    snapshot: dict[str, object] = {"overview": overview}
    if url:
        snapshot["source_url"] = url
    if fetched:
        snapshot["fetched_at"] = fetched
    actor.raw = {site: snapshot}
    await repo.save_actor(actor)
    return actor_id


async def _row(repo: Repository, actor_id: int):
    actor = await repo.get_actor(actor_id)
    assert actor is not None
    return (await repo.live_overview_translations([actor])).get(actor_id)


async def _shown(repo: Repository, actor_id: int) -> str | None:
    actor = await repo.get_actor(actor_id)
    assert actor is not None
    return display_overview(actor, await _row(repo, actor_id))


async def _stored(repo: Repository, actor_id: int) -> str | None:
    actor = await repo.get_actor(actor_id)
    assert actor is not None
    return actor.overview


async def _run(repo: Repository, translator: FakeTranslator | None, payload: ActorOverviewTranslatePayload, **kw):
    return await ActorOverviewTranslateHandler(repo, _hot(**kw), translator).handle(payload)


# ---- 三层: 原文不动, 译文另存, 显示值派生 ----


@pytest.mark.asyncio
async def test_japanese_overview_is_translated_original_untouched(repo: Repository) -> None:
    actor_id = await _actor(repo, "Sat", JA)
    translator = FakeTranslator()

    res = await _run(repo, translator, ActorOverviewTranslatePayload(actor_ids=[actor_id]))

    assert res.success and res.result is not None
    assert (res.result.translated, res.result.failed, res.result.skipped) == (1, 0, 0)
    assert await _stored(repo, actor_id) == JA  # 第一层原文原样保留, 翻译不改这一列
    assert await _shown(repo, actor_id) == ZH  # 显示值是译文
    row = await _row(repo, actor_id)
    assert row is not None
    assert row.status is OverviewTranslationStatus.OK
    assert row.source_hash == source_hash(JA) and row.source_lang == "ja"
    assert (row.model, row.prompt_digest, row.target_lang) == ("m-live", "d1", Language.ZH_CN)
    assert row.translated_at is not None and row.attempts == 1


@pytest.mark.asyncio
async def test_source_comes_from_snapshot_only_when_it_matches(repo: Repository) -> None:
    actor_id = await _actor(repo, "Src", JA)
    actor = await repo.get_actor(actor_id)
    assert actor is not None
    source = overview_source(actor)
    assert source is not None
    assert (source.kind, source.site, source.url, source.lang, source.fetched_at) == (
        "site",
        "wikipedia",
        WIKI_JA,
        "ja",
        FETCHED,
    )
    # 手写: 站点快照里的简介与当前简介对不上 → 不记站点和时间
    actor.overview = "手写的简介。"
    await repo.save_actor(actor)
    await repo.set_actor_locks(actor_id, [ActorField.OVERVIEW])
    actor = await repo.get_actor(actor_id)
    assert actor is not None
    manual = overview_source(actor)
    assert manual is not None
    assert (manual.kind, manual.site, manual.url, manual.fetched_at) == ("manual", None, None, None)
    # 未加锁而对不上 (合并等带来): 来源不明
    await repo.set_actor_locks(actor_id, [])
    actor = await repo.get_actor(actor_id)
    assert actor is not None
    unknown = overview_source(actor)
    assert unknown is not None and (unknown.kind, unknown.site) == ("unknown", None)


@pytest.mark.asyncio
async def test_missing_fetched_at_is_none_not_invented(repo: Repository) -> None:
    actor_id = await _actor(repo, "NoTime", JA, fetched=None)
    actor = await repo.get_actor(actor_id)
    assert actor is not None
    source = overview_source(actor)
    assert source is not None and source.site == "wikipedia" and source.fetched_at is None


def test_wiki_language_from_host() -> None:
    assert wiki_language("https://ja.wikipedia.org/wiki/x") == "ja"
    assert wiki_language("https://en.wikipedia.org/wiki/x") == "en"
    assert wiki_language("https://zh.wikipedia.org/zh-cn/x") == "zh"
    assert wiki_language("https://zh-yue.wikipedia.org/wiki/x") == "zh"
    assert wiki_language("https://fr.wikipedia.org/wiki/x") is None
    assert wiki_language("https://www.wikidata.org/wiki/Q1") is None
    assert wiki_language(None) is None


# ---- 语言判定 ----


@pytest.mark.asyncio
async def test_zh_wikipedia_with_kana_is_never_sent_to_llm(repo: Repository) -> None:
    """开发库里 zh 维基有 242/254 条夹假名 (人名、作品名): 来源语言是 zh, 不能当日文送翻译."""
    text = "皋月惠奈是日本AV女优, 代表作《さつき》系列。千叶县出身。"
    actor_id = await _actor(repo, "ZhKana", text, url=WIKI_ZH)
    translator = FakeTranslator()

    res = await _run(repo, translator, ActorOverviewTranslatePayload(actor_ids=[actor_id]))

    assert res.result is not None and res.result.skipped == 1 and res.result.translated == 0
    assert translator.calls == []
    row = await _row(repo, actor_id)
    assert row is not None and row.status is OverviewTranslationStatus.SKIPPED and row.source_lang == "zh"
    assert await _shown(repo, actor_id) == text


@pytest.mark.asyncio
async def test_unknown_source_language_falls_back_to_characters(repo: Repository) -> None:
    ja_id = await _actor(repo, "FbJa", JA, site="minnano", url=None)
    en_id = await _actor(repo, "FbEn", EN, site="minnano", url=None)
    han_id = await _actor(repo, "FbHan", "日本女優", site="minnano", url=None)  # 纯汉字: 判不出, 不送翻译
    zh_id = await _actor(repo, "FbZh", ZH, site="minnano", url=None)
    translator = FakeTranslator()

    res = await _run(repo, translator, ActorOverviewTranslatePayload())

    assert res.result is not None
    assert (res.result.translated, res.result.skipped) == (2, 2)
    assert sorted(t for t, _ in translator.calls) == sorted([JA, EN])
    for actor_id in (han_id, zh_id):
        row = await _row(repo, actor_id)
        assert row is not None and row.status is OverviewTranslationStatus.SKIPPED
    assert await _shown(repo, ja_id) == ZH and await _shown(repo, en_id) == ZH_EN


@pytest.mark.asyncio
async def test_force_lang_translates_as_japanese(repo: Repository) -> None:
    text = "皋月惠奈是日本AV女优, 代表作《さつき》系列。"
    actor_id = await _actor(repo, "Forced", text, url=WIKI_ZH)
    translator = FakeTranslator({text: "强制译文。"})
    with pytest.raises(ValidationError):
        ActorOverviewTranslatePayload(force_lang="ja")  # 必须指定演员

    res = await _run(repo, translator, ActorOverviewTranslatePayload(actor_ids=[actor_id], force_lang="ja"))

    assert res.result is not None and res.result.translated == 1
    assert translator.calls == [(text, False)]
    row = await _row(repo, actor_id)
    assert row is not None and row.source_lang == "ja"


def test_payload_guards() -> None:
    with pytest.raises(ValidationError):
        ActorOverviewTranslatePayload(force=True)  # 全部重新翻译需要显式确认
    ActorOverviewTranslatePayload(force=True, confirm_all=True)
    with pytest.raises(ValidationError):
        ActorOverviewTranslatePayload(actor_ids=list(range(1001)))
    ActorOverviewTranslatePayload(actor_ids=list(range(1000)), force=True)


@pytest.mark.asyncio
async def test_zh_variant_conversion_for_traditional_target(repo: Repository) -> None:
    actor_id = await _actor(repo, "Tw", ZH, url=WIKI_ZH)
    hot = _hot()
    hot.scraping.field_language[MetadataField.PLOT] = Language.ZH_TW

    res = await ActorOverviewTranslateHandler(repo, hot, FakeTranslator()).handle(
        ActorOverviewTranslatePayload(actor_ids=[actor_id])
    )

    assert res.result is not None and res.result.translated == 1
    row = await _row(repo, actor_id)
    assert row is not None and row.prompt_digest == "zhconv" and row.model is None
    shown = await _shown(repo, actor_id)
    assert shown is not None and shown != ZH and "女優" in shown  # 简体转成繁体
    assert await _stored(repo, actor_id) == ZH
    assert chinese_variant("简体", Language.ZH_CN) == "简体"
    assert chinese_variant("简体", Language.ZH_TW) != "简体"


# ---- 失败与 M7 ----


@pytest.mark.asyncio
async def test_failure_keeps_original_and_marks_failed(repo: Repository) -> None:
    actor_id = await _actor(repo, "Fail", JA)

    res = await _run(repo, FakeTranslator(fail=True), ActorOverviewTranslatePayload(actor_ids=[actor_id]))

    assert res.result is not None and res.result.failed == 1
    assert res.result.failures and "timeout" in res.result.failures[0]
    assert await _shown(repo, actor_id) == JA
    row = await _row(repo, actor_id)
    assert row is not None
    assert row.status is OverviewTranslationStatus.FAILED
    assert row.error_kind == "timeout" and row.translated_text is None
    failed, total = await repo.browse_actors(ActorBrowseParams(overview_translation=ActorOverviewFilter.FAILED))
    assert [i.id for i in failed] == [actor_id] and total == 1


@pytest.mark.asyncio
async def test_failure_record_keeps_retry_strategy(repo: Repository) -> None:
    actor_id = await _actor(repo, "FailRetry", JA)
    translator = FakeTranslator(fail=True)
    translator.fail_retry = "minimal_prompt+temperature=0.7"

    await _run(repo, translator, ActorOverviewTranslatePayload(actor_ids=[actor_id]))

    row = await _row(repo, actor_id)
    assert row is not None and row.error_retry == "minimal_prompt+temperature=0.7"


@pytest.mark.asyncio
async def test_failure_record_without_retry_has_none(repo: Repository) -> None:
    actor_id = await _actor(repo, "FailNoRetry", JA)
    await _run(repo, FakeTranslator(fail=True), ActorOverviewTranslatePayload(actor_ids=[actor_id]))
    row = await _row(repo, actor_id)
    assert row is not None and row.error_retry is None


@pytest.mark.asyncio
async def test_exception_kind_is_classified(repo: Repository) -> None:
    actor_id = await _actor(repo, "Boom", JA)
    translator = FakeTranslator()
    translator.raises = TimeoutError("slow")

    res = await _run(repo, translator, ActorOverviewTranslatePayload(actor_ids=[actor_id]))

    assert res.result is not None and res.result.failed == 1
    row = await _row(repo, actor_id)
    assert row is not None and row.error_kind == str(TranslationFailureKind.TIMEOUT)


@pytest.mark.parametrize(
    ("source", "lang", "output"),
    [
        (JA, "ja", JA),  # 与原文相同
        (JA, "ja", "さつき恵奈は日本のAV女優です。千葉県の出身。"),  # 仍是日文
        (EN, "en", EN + "!"),  # 英文来源但译文没有汉字
    ],
)
@pytest.mark.asyncio
async def test_invalid_output_is_failed(repo: Repository, source: str, lang: str, output: str) -> None:
    actor_id = await _actor(repo, "Inv", source, url=f"https://{lang}.wikipedia.org/wiki/x")

    res = await _run(repo, FakeTranslator({source: output}), ActorOverviewTranslatePayload(actor_ids=[actor_id]))

    assert res.result is not None and res.result.failed == 1
    row = await _row(repo, actor_id)
    assert row is not None and row.error_kind == "invalid_output" and row.translated_text is None
    assert await _shown(repo, actor_id) == source


def test_still_source_language() -> None:
    assert still_source_language("さつき恵奈は女優です。", "ja")
    assert not still_source_language(ZH, "ja")
    assert not still_source_language("皋月惠奈是女优, 代表作《さつき》。", "ja")  # 夹少量假名人名不算
    assert still_source_language("Ena is an actress.", "en")
    assert not still_source_language(ZH_EN, "en")


# ---- 补译口径、锁定、重译 ----


@pytest.mark.asyncio
async def test_backfill_only_handles_untranslated_or_failed(repo: Repository) -> None:
    done = await _actor(repo, "Done", JA)
    failed = await _actor(repo, "Retry", "ひなたは女優。東京都出身で多くの作品に出演した。")
    fresh = await _actor(repo, "Fresh", "みずきは女優。大阪府出身で人気がある。")
    chinese = await _actor(repo, "Han", ZH, url=WIKI_ZH)
    empty = await _actor(repo, "Empty", None)
    table = {
        JA: ZH,
        "ひなたは女優。東京都出身で多くの作品に出演した。": "日向是女优。",
        "みずきは女優。大阪府出身で人気がある。": "瑞希是女优。",
    }
    translator = FakeTranslator(table)
    await _run(repo, translator, ActorOverviewTranslatePayload(actor_ids=[done]))
    await _run(repo, FakeTranslator(fail=True), ActorOverviewTranslatePayload(actor_ids=[failed]))
    translator.calls.clear()

    pending = await repo.list_overview_translate_candidates()
    assert sorted(pending) == sorted([failed, fresh, chinese])
    assert empty not in pending and done not in pending

    res = await _run(repo, translator, ActorOverviewTranslatePayload())
    assert res.result is not None
    assert (res.result.requested, res.result.translated, res.result.skipped) == (3, 2, 1)
    assert await _shown(repo, done) == ZH
    assert await repo.list_overview_translate_candidates() == []


@pytest.mark.asyncio
async def test_force_retranslates_bypassing_cache(repo: Repository) -> None:
    actor_id = await _actor(repo, "Force", JA)
    translator = FakeTranslator()
    await _run(repo, translator, ActorOverviewTranslatePayload(actor_ids=[actor_id]))
    translator.table = {JA: ZH + "改"}

    res = await _run(repo, translator, ActorOverviewTranslatePayload(actor_ids=[actor_id], force=True))

    assert res.result is not None and res.result.translated == 1
    assert translator.calls[-1] == (JA, False)
    assert await _shown(repo, actor_id) == ZH + "改"
    row = await _row(repo, actor_id)
    assert row is not None and row.attempts == 2


@pytest.mark.asyncio
async def test_locked_site_overview_is_still_translated(repo: Repository) -> None:
    """锁只防重刮覆盖原文, 不挡翻译: 站点来源的简介即使被锁也照常翻译."""
    actor_id = await _actor(repo, "LockedSite", JA)
    await repo.set_actor_locks(actor_id, [ActorField.OVERVIEW])

    res = await _run(repo, FakeTranslator(), ActorOverviewTranslatePayload(actor_ids=[actor_id]))

    assert res.result is not None and res.result.translated == 1
    assert await _stored(repo, actor_id) == JA and await _shown(repo, actor_id) == ZH


@pytest.mark.asyncio
async def test_manual_overview_is_skipped_and_leaves_pending(repo: Repository) -> None:
    """用户手写并加锁的文字 (快照里没有) 不翻译, 记为 skipped; 全部重译的候选里不含它."""
    actor_id = await _actor(repo, "Manual", JA)
    actor = await repo.get_actor(actor_id)
    assert actor is not None
    actor.overview = "手写的日文简介。ひらがなも含む。"
    await repo.save_actor(actor)
    await repo.set_actor_locks(actor_id, [ActorField.OVERVIEW])
    translator = FakeTranslator()
    assert actor_id not in await repo.list_overview_translate_candidates(include_done=True)

    res = await _run(repo, translator, ActorOverviewTranslatePayload(actor_ids=[actor_id]))
    forced = await _run(repo, translator, ActorOverviewTranslatePayload(actor_ids=[actor_id], force=True))

    assert res.result is not None and res.result.skipped == 1 and translator.calls == []
    assert forced.result is not None and forced.result.requested == 0
    row = await _row(repo, actor_id)
    assert row is not None and row.status is OverviewTranslationStatus.SKIPPED
    pending, _ = await repo.browse_actors(ActorBrowseParams(overview_translation=ActorOverviewFilter.PENDING))
    assert actor_id not in [i.id for i in pending]


@pytest.mark.asyncio
async def test_unlock_after_translation_keeps_record_matching(repo: Repository) -> None:
    actor_id = await _actor(repo, "Unlock", JA)
    await _run(repo, FakeTranslator(), ActorOverviewTranslatePayload(actor_ids=[actor_id]))
    await repo.set_actor_locks(actor_id, [ActorField.OVERVIEW])
    assert await _shown(repo, actor_id) == ZH  # 加锁不影响已有译文的显示
    await repo.set_actor_locks(actor_id, [])
    assert await _shown(repo, actor_id) == ZH
    assert await repo.list_overview_translate_candidates() == []


@pytest.mark.asyncio
async def test_translator_unavailable_fails_task(repo: Repository) -> None:
    res = await _run(repo, None, ActorOverviewTranslatePayload(), llm=False)
    assert not res.success and res.error


@pytest.mark.parametrize(("limit", "expected_peak"), [(1, 1), (3, 3), (10, 5)])
@pytest.mark.asyncio
async def test_actors_are_translated_concurrently_up_to_llm_limit(
    repo: Repository, limit: int, expected_peak: int
) -> None:
    """任务内同时翻几个演员跟 llm.max_concurrency; 演员数少于上限时以演员数为准, 结果与一个一个翻相同."""
    texts = [f"女優{i}は東京都出身。多くの作品に出演した。" for i in range(5)]
    ids = [await _actor(repo, f"Par{i}", text) for i, text in enumerate(texts)]

    class Slow(FakeTranslator):
        inflight = 0
        peak = 0

        async def translate_overview(
            self, text: str, target: Language, *, use_cache: bool = True, glossary: Sequence[str] = ()
        ) -> str | None:
            Slow.inflight += 1
            Slow.peak = max(Slow.peak, Slow.inflight)
            await asyncio.sleep(0.2)  # 远长于一个演员的库读写, 并发的几个必然在途重叠
            Slow.inflight -= 1
            return await super().translate_overview(text, target, use_cache=use_cache, glossary=glossary)

    hot = _hot()
    hot.llm.max_concurrency = limit
    translator = Slow({t: f"译{i}" for i, t in enumerate(texts)})
    res = await ActorOverviewTranslateHandler(repo, hot, translator).handle(ActorOverviewTranslatePayload())

    assert res.result is not None and res.result.translated == 5 and res.result.failed == 0
    assert Slow.peak == expected_peak
    assert [await _shown(repo, i) for i in ids] == [f"译{i}" for i in range(5)]


@pytest.mark.asyncio
async def test_one_actor_raising_cancels_the_rest_and_fails_task(repo: Repository) -> None:
    """并发处理中某个演员抛出程序异常: 其余在途的被取消、不留后台残留, 异常照旧让任务失败."""
    ids = [await _actor(repo, f"Boom{i}", f"女優{i}は大阪府出身。多くの作品に出演した。") for i in range(4)]
    started: list[int] = []
    finished: list[int] = []

    class Handler(ActorOverviewTranslateHandler):
        async def _step(self, actor_id: int, result, **kw) -> bool:  # type: ignore[override]
            started.append(actor_id)
            if actor_id == ids[0]:
                raise RuntimeError("db gone")
            await asyncio.sleep(10)
            finished.append(actor_id)
            return False

    hot = _hot()
    hot.llm.max_concurrency = 4
    with pytest.raises(RuntimeError, match="db gone"):
        await Handler(repo, hot, FakeTranslator()).handle(ActorOverviewTranslatePayload(actor_ids=ids))
    assert sorted(started) == sorted(ids) and finished == []


# ---- 竞态: 翻译期间原文被换掉 ----


@pytest.mark.asyncio
async def test_overview_changed_during_translation_discards_result(repo: Repository) -> None:
    actor_id = await _actor(repo, "Race", JA)
    other = "みずきは別の女優。大阪府出身で人気がある。"

    class Racing(FakeTranslator):
        async def translate_overview(
            self, text: str, target: Language, *, use_cache: bool = True, glossary: Sequence[str] = ()
        ) -> str | None:
            result = await super().translate_overview(text, target, use_cache=use_cache)
            actor = await repo.get_actor(actor_id)
            assert actor is not None
            actor.overview = other  # 又一次刮削把原文换了
            await repo.save_actor(actor)
            return result

    res = await _run(repo, Racing(), ActorOverviewTranslatePayload(actor_ids=[actor_id]))

    assert res.result is not None and res.result.unchanged == 1 and res.result.translated == 0
    assert await _stored(repo, actor_id) == other  # 没被覆盖
    assert await _shown(repo, actor_id) == other and await _row(repo, actor_id) is None


@pytest.mark.asyncio
async def test_rescrape_with_changed_source_ignores_stale_translation(repo: Repository) -> None:
    actor_id = await _actor(repo, "Stale", JA)
    await _run(repo, FakeTranslator(), ActorOverviewTranslatePayload(actor_ids=[actor_id]))
    actor = await repo.get_actor(actor_id)
    assert actor is not None
    actor.overview = JA + "追記。"
    await repo.save_actor(actor)

    assert await _row(repo, actor_id) is None  # 旧译文对不上当前原文
    assert await _shown(repo, actor_id) == JA + "追記。"
    assert actor_id in await repo.list_overview_translate_candidates()
    # 原文改回去, 旧译文又对得上, 不必重译
    actor.overview = JA
    await repo.save_actor(actor)
    assert await _shown(repo, actor_id) == ZH


# ---- 合并、清空 ----


@pytest.mark.asyncio
async def test_merge_moves_translation_to_target(repo: Repository) -> None:
    src = await _actor(repo, "MergeSrc", JA)
    dst = await _actor(repo, "MergeDst", None)
    await _run(repo, FakeTranslator(), ActorOverviewTranslatePayload(actor_ids=[src]))

    await repo.merge_facets(FacetKind.ACTOR, dst, [src])

    target = await repo.get_actor(dst)
    assert target is not None and target.overview == JA  # 原文并入目标
    assert await _shown(repo, dst) == ZH  # 译文按哈希对上, 不必重译
    assert await repo.get_actor(src) is None


@pytest.mark.asyncio
async def test_clear_person_removes_translation_records(repo: Repository) -> None:
    actor_id = await _actor(repo, "Clear", JA)
    await _run(repo, FakeTranslator(), ActorOverviewTranslatePayload(actor_ids=[actor_id]))

    await repo.clear_actor_person(actor_id)

    assert await _stored(repo, actor_id) is None
    assert await repo.overview_statuses([actor_id]) == {}
    actor = await repo.get_actor(actor_id)
    assert actor is not None
    actor.overview = JA
    await repo.save_actor(actor)
    assert await _row(repo, actor_id) is None  # 记录已随清空删除


# ---- 后继、推送顺序、优先级 ----


@pytest.mark.asyncio
async def test_actor_scrape_queues_translation_only_then_it_pushes(repo: Repository) -> None:
    actor_id = await _actor(repo, "Scraped", None)

    class Crawler:
        async def fetch(self, name: str) -> ActorMetadata | None:
            return ActorMetadata(name=name, overview=JA)

    class Factory:
        async def get_actor_crawlers(self, names: Iterable[str]) -> Mapping[str, ActorFetcher]:
            return {n: Crawler() for n in names if n == SiteName.MINNANO}

    hot = _hot(push=True)
    hot.actor_scraping = ActorScrapingConfig(
        profile_sites=[SiteName.MINNANO], image_sites=[], download_images=False, auto_push=True
    )
    hot.media_server = MediaServerConfig(url="http://media.local:8096", api_key="key")
    actor = await repo.get_actor(actor_id)
    assert actor is not None
    actor.gender = ActorGender.FEMALE
    await repo.save_actor(actor)
    handler = ActorScrapeHandler(repo, Factory(), AsyncMock(), hot, web_client=None)

    res = await handler.handle(ActorScrapePayload(actor_id=actor_id))

    assert res.success
    # 有简介要翻译时推送等翻译完成后再入队: 刮削只排翻译, 不排推送
    assert [f.task_type for f in res.followups] == [TaskType.ACTOR_OVERVIEW_TRANSLATE]
    followup = res.followups[0]
    assert followup.key == f"actor-overview-translate:{actor_id}"
    assert followup.priority == OVERVIEW_TRANSLATE_PRIORITY == -2
    payload = ActorOverviewTranslatePayload.model_validate(followup.payload)
    assert payload.push_after
    run = await ActorOverviewTranslateHandler(repo, hot, FakeTranslator()).handle(payload)
    assert await _shown(repo, actor_id) == ZH
    assert [f.task_type for f in run.followups] == [TaskType.ACTOR_PUSH]  # 翻译完成后才入队推送
    assert run.followups[0].payload["actor_ids"] == [actor_id]
    # 再刮一次原文没变: 已经译过, 不再排翻译, 直接推送
    again = await handler.handle(ActorScrapePayload(actor_id=actor_id))
    assert again.success
    assert [f.task_type for f in again.followups] == [TaskType.ACTOR_PUSH]
    assert again.followups[0].payload["actor_ids"] == [actor_id]


@pytest.mark.asyncio
async def test_same_queued_translation_is_reused(repo: Repository) -> None:
    """同一演员连着刮两次: 排着的补译还没跑就复用, 不排第二条; 已经在跑的 (可能读过旧简介) 与载荷不同的另排."""
    kind = TaskType.ACTOR_OVERVIEW_TRANSLATE
    payload = ActorOverviewTranslatePayload(actor_ids=[7], push_after=True).model_dump(mode="json")
    other = ActorOverviewTranslatePayload(actor_ids=[7], force=True).model_dump(mode="json")

    async def scraped(actor_id: int, follow: dict[str, object], priority: int = -2) -> Task:
        parent = await repo.create_task(
            task_type=TaskType.ACTOR_SCRAPE, payload=ActorScrapePayload(actor_id=actor_id), priority=100
        )
        claimed = await repo.claim_next_task()
        assert claimed is not None and claimed.id == parent.id and claimed.id is not None
        [child] = await repo.complete_task_with_followups(claimed.id, {}, [("t", kind, follow, priority)])
        return child

    first = await scraped(1, payload)
    second = await scraped(2, payload, priority=-1)
    assert second.id == first.id and second.priority == -1
    assert (await scraped(3, other)).id != first.id
    running = await repo.claim_next_task()
    assert running is not None and running.id == first.id
    assert (await scraped(4, payload)).id != first.id
    assert await repo.count_tasks(task_types=[kind]) == 3


@pytest.mark.asyncio
async def test_translation_enqueues_push_only_when_display_changes(repo: Repository) -> None:
    changed = await _actor(repo, "PushYes", JA)
    same = await _actor(repo, "PushNo", ZH, url=WIKI_ZH)
    hot = _hot(push=True)

    res = await ActorOverviewTranslateHandler(repo, hot, FakeTranslator()).handle(ActorOverviewTranslatePayload())

    assert [f.task_type for f in res.followups] == [TaskType.ACTOR_PUSH]
    assert res.followups[0].payload["actor_ids"] == [changed]
    assert same not in res.followups[0].payload["actor_ids"]
    quiet = await ActorOverviewTranslateHandler(repo, _hot(), FakeTranslator()).handle(
        ActorOverviewTranslatePayload(actor_ids=[changed], force=True)
    )
    assert quiet.followups == []  # 没配媒体服务器 / 自动推送关闭


@pytest.mark.asyncio
async def test_followup_gating() -> None:
    assert overview_translate_followups(1, None, _hot()) == []
    assert overview_translate_followups(1, JA, _hot(llm=False)) == []
    assert len(overview_translate_followups(1, JA, _hot())) == 1


@pytest.mark.parametrize(
    ("overview", "english_model", "priority"),
    [
        (JA, "qwen", -2),
        (EN, "qwen", -3),  # 另用一个模型: 等日文的全部译完
        (EN, "", -2),  # 没配英译模型: 同一个模型译, 不用排后
        (EN, "sakura", -2),  # 与主模型相同
    ],
)
def test_romanized_overviews_wait_for_the_japanese_ones(overview: str, english_model: str, priority: int) -> None:
    hot = _hot()
    hot.llm = hot.llm.model_copy(update={"model": "sakura", "english_model": english_model})
    [followup] = overview_translate_followups(1, overview, hot)
    assert followup.priority == priority


def test_default_type_concurrency_limits_overview_translation() -> None:
    # 内置默认只在 worker 一处; 配置模型默认为空, 用户列出同一类型则以用户为准
    assert DEFAULT_TYPE_CONCURRENCY == {
        TaskType.ACTOR_OVERVIEW_TRANSLATE: 1,
        TaskType.ACTOR_DUP_MERGE: 1,
        TaskType.FACET_NAMES_SYNC: 1,
        TaskType.GENRE_CANONICALIZE: 1,
        TaskType.PERFORMER_FLAG_SYNC: 1,
        TaskType.PERFORMER_FLAG_RECOMPUTE: 1,
        TaskType.JAVLIBRARY_SYNC: 1,
        TaskType.COMPILATION_SYNC: 1,
        TaskType.JAVLIBRARY_WANT: 1,
        TaskType.FORUM_SEARCH: 1,
        TaskType.CLOUD115_SCAN: 1,
        TaskType.CLOUD115_APPLY: 1,
        TaskType.SOURCE_GAP_SCAN: 1,  # (fork)
        TaskType.R18_IMPORT: 1,  # (fork)
        TaskType.R18_ROLLBACK: 1,  # (fork)
        TaskType.TRANSCODE_REPLACE: 1,
        TaskType.REVIEW_REJUDGE: 1,
        TaskType.RECOMPUTE: 1,
        TaskType.OUTPUTS_STALE_CHECK: 1,
        TaskType.FILE_MARKS: 1,
        TaskType.SOURCES_PAGES_CHECK: 1,
        TaskType.LINEAGE_BACKFILL: 1,
        TaskType.NAME_LOCALIZE: 1,
        TaskType.ACTOR_SCRAPE: 4,
    }
    assert HotSettings().worker.type_concurrency == {}


@pytest.mark.asyncio
async def test_translator_unavailable_still_pushes_for_scrape_followup(repo: Repository) -> None:
    actor_id = await _actor(repo, "NoTr", JA)
    hot = _hot(push=True)

    res = await ActorOverviewTranslateHandler(repo, hot, None).handle(
        ActorOverviewTranslatePayload(actor_ids=[actor_id], push_after=True)
    )

    assert res.success and res.result is not None and res.result.failed == 1
    assert [f.task_type for f in res.followups] == [TaskType.ACTOR_PUSH]  # 翻译做不了也把原文推上去


def test_text_language_prefers_chinese_only_hanzi_over_kana() -> None:
    from amane.db.actor_overview import text_language

    assert text_language("皋月惠奈是日本AV女优，出道后拍摄了许多作品，代表作《さつき》系列。") == "zh"  # 夹假名的中文
    assert text_language(JA) == "ja"
    assert text_language("日本女優") is None
    assert text_language("単独の异体字は髙") == "ja"  # 日文里偶有的异体字不足 2 个, 不算中文证据


# ---- 专名保护 (Q139): 假名人名不得被改成汉字, 占位符还原, 重试, 失败不入库 ----

NAME = "水谷あおい"
OTHER = "斎藤まりな"
STUDIO = "マドンナ"
NAMES_JA = f"{NAME}は{STUDIO}専属の女優。{OTHER}と共演した。千葉県出身。"


class GuardTranslator(FakeTranslator):
    """按调用序号回放输出; 记录收到的 (含占位符的) 文本."""

    def __init__(self, outputs: list[str | None]) -> None:
        super().__init__({})
        self.outputs = outputs
        self.glossaries: list[list[str]] = []

    async def translate_overview(
        self, text: str, target: Language, *, use_cache: bool = True, glossary: list[str] | None = None
    ) -> str | None:
        self.calls.append((text, use_cache))
        self.glossaries.append(glossary or [])
        return self.outputs[min(len(self.calls), len(self.outputs)) - 1]


async def _names_setup(repo: Repository) -> int:
    actor_id = await _actor(repo, NAME, NAMES_JA)
    await repo.upsert_metadata(number="OV-OTHER", actors=[OTHER], studio=STUDIO)
    return actor_id


@pytest.mark.asyncio
async def test_names_are_protected_with_placeholders_and_restored_verbatim(repo: Repository) -> None:
    actor_id = await _names_setup(repo)
    translator = GuardTranslator(["⟦T1⟧是Madonna的专属女优。曾与⟦T2⟧合作。千叶县出身。"])

    res = await _run(repo, translator, ActorOverviewTranslatePayload(actor_ids=[actor_id]))

    assert res.result is not None and res.result.translated == 1
    sent = translator.calls[0][0]
    assert NAME not in sent and OTHER not in sent  # 人名没送给模型
    assert STUDIO in sent  # 片商不做占位符, 只进提示词参考表
    assert sent.count("⟦T") == 2
    assert translator.glossaries == [[STUDIO]]
    assert (
        await _shown(repo, actor_id) == f"{NAME}是Madonna的专属女优。曾与{OTHER}合作。千叶县出身。"
    )  # 原样, 斎藤 没变 斋藤


@pytest.mark.asyncio
async def test_alias_of_actor_is_protected(repo: Repository) -> None:
    text = "別名のさくら藍としても活動。千葉県出身の女優。"
    actor_id = await _actor(repo, "AliasOwner", text)
    actor = await repo.get_actor(actor_id)
    assert actor is not None
    await repo.save_actor(actor, aliases=["さくら藍"])
    translator = GuardTranslator(["也以⟦T1⟧的名义活动。千叶县出身的女优。"])

    await _run(repo, translator, ActorOverviewTranslatePayload(actor_ids=[actor_id]))

    assert "さくら藍" not in translator.calls[0][0] and "⟦T1⟧" in translator.calls[0][0]
    assert await _shown(repo, actor_id) == "也以さくら藍的名义活动。千叶县出身的女优。"


@pytest.mark.asyncio
async def test_altered_names_retry_once_bypassing_cache_then_succeed(repo: Repository) -> None:
    actor_id = await _names_setup(repo)
    translator = GuardTranslator(
        [
            "水谷蔚是玛当劳专属女优。曾与斋藤麻里奈合作。千叶县出身。",  # 第一次: 占位符全丢, 名字被改
            "⟦T1⟧是Madonna的专属女优。曾与⟦T2⟧合作。千叶县出身。",
        ]
    )

    res = await _run(repo, translator, ActorOverviewTranslatePayload(actor_ids=[actor_id]))

    assert res.result is not None and (res.result.translated, res.result.failed) == (1, 0)
    assert [use_cache for _, use_cache in translator.calls] == [True, False]
    shown = await _shown(repo, actor_id)
    assert shown is not None and NAME in shown and "蔚" not in shown


@pytest.mark.asyncio
@pytest.mark.parametrize("bad", ["⟦T1⟧はマドンナの専属女優。千葉県出身です。", None])
async def test_untranslated_answer_is_asked_again_without_the_cache(repo: Repository, bad: str | None) -> None:
    """第一次拿到的 (可能是缓存里的) 还是日文: 跳过缓存再问一次; 没有译文的是服务失败, 不再问."""
    actor_id = await _names_setup(repo)
    translator = GuardTranslator([bad, "⟦T1⟧是Madonna的专属女优。曾与⟦T2⟧合作。千叶县出身。"])

    res = await _run(repo, translator, ActorOverviewTranslatePayload(actor_ids=[actor_id]))

    assert res.result is not None and res.result.translated == (1 if bad else 0)
    assert [use_cache for _, use_cache in translator.calls] == ([True, False] if bad else [True])


@pytest.mark.asyncio
async def test_altered_names_twice_is_failed_and_not_stored(repo: Repository) -> None:
    actor_id = await _names_setup(repo)
    bad = "水谷蔚是玛当劳专属女优。千叶县出身。"
    translator = GuardTranslator([bad, bad])

    res = await _run(repo, translator, ActorOverviewTranslatePayload(actor_ids=[actor_id]))

    assert res.result is not None and (res.result.failed, res.result.translated) == (1, 0)
    assert res.result.failures and "names_altered" in res.result.failures[0]
    assert len(translator.calls) == 2
    row = await _row(repo, actor_id)
    assert row is not None and row.status is OverviewTranslationStatus.FAILED
    assert row.error_kind == "names_altered" and row.translated_text is None
    assert await _shown(repo, actor_id) == NAMES_JA  # 显示原文
    [retry] = [f for f in res.followups if f.task_type is TaskType.ACTOR_OVERVIEW_TRANSLATE]
    assert (retry.payload["actor_ids"], retry.payload["retried"], retry.payload["force"]) == ([actor_id], 1, True)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("kind", "retried", "queued"),
    [
        (TranslationFailureKind.INVALID_OUTPUT, 0, True),
        (TranslationFailureKind.NAMES_ALTERED, 2, True),
        (TranslationFailureKind.NAMES_ALTERED, 3, False),  # 次数用完
        (TranslationFailureKind.UNREACHABLE, 0, False),  # 服务连不上 / 超时 / 模型不存在不算答得不合格
        (TranslationFailureKind.TIMEOUT, 0, False),
        (TranslationFailureKind.MODEL_NOT_FOUND, 0, False),
    ],
)
async def test_unusable_answer_without_an_earlier_translation_is_queued_again(
    repo: Repository, kind: TranslationFailureKind, retried: int, queued: bool
) -> None:
    class Bad(FakeTranslator):
        async def translate_overview(self, *a: object, **k: object) -> None:
            record_failure(MetadataField.PLOT, kind)

    actor_id = await _actor(repo, "Unusable", JA)
    payload = ActorOverviewTranslatePayload(actor_ids=[actor_id], force=bool(retried), retried=retried)

    res = await _run(repo, Bad(), payload)
    judged = task_outcome.apply(TaskType.ACTOR_OVERVIEW_TRANSLATE, payload.model_dump(mode="json"), res)

    assert judged.success is False and judged.keep_followups  # 一条也没译成判失败, 后继照建
    retries = [f for f in judged.followups if f.task_type is TaskType.ACTOR_OVERVIEW_TRANSLATE]
    assert len(retries) == int(queued)
    if queued:
        assert judged.retry is not None and not judged.retry.network  # 不再另排一份整任务自动重试


@pytest.mark.asyncio
async def test_traditional_target_does_not_convert_restored_names(repo: Repository) -> None:
    actor_id = await _actor(repo, "斎藤みお", "斎藤みおは日本の女優。千葉県出身で人気がある。")
    hot = _hot()
    hot.scraping.field_language[MetadataField.PLOT] = Language.ZH_CN
    translator = GuardTranslator(["⟦T1⟧是日本女优。千叶县出身，很受欢迎。"])

    await ActorOverviewTranslateHandler(repo, hot, translator).handle(
        ActorOverviewTranslatePayload(actor_ids=[actor_id])
    )

    shown = await _shown(repo, actor_id)
    assert shown is not None and shown.startswith("斎藤みお")  # 不是 斋藤


def test_actor_terms_tiers() -> None:
    from amane.handlers.translate_terms import actor_terms, usable_term

    known = (["三上悠亜", "ひな", "田中"], ["マドンナ", "無垢"], ["あおい"])
    text = "水谷あおいは三上悠亜と田中と共演、マドンナの無垢シリーズ。ひなた。"
    required, optional, glossary = actor_terms("水谷あおい", ["あおい"], text, known)
    assert required == ["水谷あおい", "三上悠亜"]
    assert optional == ["田中", "あおい"]  # 2 个汉字的其他演员名可省略
    renamed = ("水谷あおい", ["伊藤菜桜", "菜桜子"], "伊藤 菜桜（いとう なお）は女優。菜桜子とも。", known)
    assert actor_terms(*renamed)[:2] == (["伊藤菜桜", "菜桜子"], ["いとう なお"])  # 开头写的旧名与正文里的别名不可省略
    assert glossary == [
        "マドンナ",
        "無垢",
    ]  # 片商 / 系列只进参考表  # 纯汉字片商 / 系列与别名可省略; 过短的假名名「ひな」不全库匹配
    alone = "宮崎 リン（みやざき りん）は女優。ファンからリンちゃんと呼ばれ、レイラと共演。リングも得意。"
    assert actor_terms("宮崎 リン", ["リン"], alone, ([], [], []))[0] == ["宮崎 リン", "リン"]  # 单独写出的名也要保护
    ordinary = "可愛い女優。熟女系のマドンナ専属、杏樹と三宮つばき。"
    known = ([], ["マドンナ"], ["可愛", "熟女", "マドンナ", "杏樹", "三宮つばき"])
    assert actor_terms("水谷あおい", ["可愛", "マドンナ"], ordinary, known) == ([], ["三宮つばき"], ["マドンナ"])
    assert (
        usable_term("田中")
        and not usable_term("アイドル")
        and usable_term("アイドル", own=True)
        and not usable_term("ひな")
        and usable_term("ひな", own=True)
        and not usable_term("愛", own=True)
    )


@pytest.mark.asyncio
async def test_force_retranslate_names_altered_keeps_previous_ok_translation(repo: Repository) -> None:
    """强制重译被校验挡下: 原有的 OK 译文保留 (旧译文可能是好的), 只记一次失败尝试; 旧的坏译文要强制重译成功才会更新."""
    actor_id = await _names_setup(repo)
    good = GuardTranslator(["⟦T1⟧是Madonna的专属女优。曾与⟦T2⟧合作。千叶县出身。"])
    await _run(repo, good, ActorOverviewTranslatePayload(actor_ids=[actor_id]))
    shown_before = await _shown(repo, actor_id)
    stamp_before = (await _row(repo, actor_id)).translated_at  # type: ignore[union-attr]
    bad = "水谷蔚是玛当劳专属女优。千叶县出身。"

    res = await _run(repo, GuardTranslator([bad, bad]), ActorOverviewTranslatePayload(actor_ids=[actor_id], force=True))

    assert res.result is not None and res.result.failed == 1 and res.result.translated == 0
    assert await _shown(repo, actor_id) == shown_before  # 仍显示旧译文
    row = await _row(repo, actor_id)
    assert row is not None and row.status is OverviewTranslationStatus.OK and row.translated_text == shown_before
    assert row.error_kind == "names_altered" and row.attempts == 2  # 失败尝试记在原记录上
    assert row.translated_at == stamp_before  # 重译失败不改 translated_at (仍是现有译文的生成时间)
    # 之后强制重译成功才更新
    await _run(repo, good, ActorOverviewTranslatePayload(actor_ids=[actor_id], force=True))
    row = await _row(repo, actor_id)
    assert row is not None and row.error_kind is None and row.status is OverviewTranslationStatus.OK


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", [TranslationFailureKind.HTTP_ERROR, TranslationFailureKind.INVALID_OUTPUT])
async def test_failed_retranslation_keeps_the_previous_translation(
    repo: Repository, kind: TranslationFailureKind
) -> None:
    """服务没给出译文或答的不是译文: 原有译文照旧显示, 不换成日文原文."""

    class Down(FakeTranslator):
        async def translate_overview(self, *a: object, **k: object) -> None:
            record_failure(MetadataField.PLOT, kind)

    actor_id = await _actor(repo, "Kept", JA)
    await _run(repo, FakeTranslator(), ActorOverviewTranslatePayload(actor_ids=[actor_id]))
    assert await _shown(repo, actor_id) == ZH

    res = await _run(repo, Down(), ActorOverviewTranslatePayload(actor_ids=[actor_id], force=True))

    assert res.result is not None and res.result.failed == 1
    assert await _shown(repo, actor_id) == ZH
    row = await _row(repo, actor_id)
    assert row is not None and row.status is OverviewTranslationStatus.OK and row.error_kind == str(kind)


@pytest.mark.asyncio
async def test_short_katakana_names_do_not_match_inside_words(repo: Repository) -> None:
    """全库匹配: 3 字内纯片假名名字不参与; 长一点的片假名名字要有词边界."""
    text = "ニックネームはテクニックが好きなレッドドラゴン推し。千葉県出身の女優。"
    actor_id = await _actor(repo, "Boundary", text)
    await repo.upsert_metadata(number="OV-B1", actors=["ニック", "レッド", "ドラゴン"])
    translator = GuardTranslator(["昵称喜欢技巧的红龙派。千叶县出身的女优。"])

    await _run(repo, translator, ActorOverviewTranslatePayload(actor_ids=[actor_id]))

    sent = translator.calls[0][0]
    assert "ニックネーム" in sent and "テクニック" in sent  # 没被占位符切碎
    assert "レッドドラゴン" in sent or "⟦T" not in sent.replace("ドラゴン", "")


def test_actor_terms_protect_the_opening_reading_and_aliases_in_prose() -> None:
    from amane.handlers.translate_terms import actor_terms
    from amane.llm.term_guard import protect
    from amane.llm.translation_check import opening_readings

    text = "春陽 モカ（はるひ モカ、2002年生まれ）は、日本のAV女優。七星ユリア名義もある（ゆりあ）。"
    required, optional, _ = actor_terms("春陽 モカ", ["七星ユリア", "ゆりあ"], text, ([], [], []))
    assert "はるひ モカ" in optional
    assert "七星ユリア" in required
    assert "ゆりあ" in optional  # 纯平假名、只在括号里的别名照旧可省略
    guarded = protect(text, required, optional, droppable=opening_readings(text))
    reading = guarded.terms.index("はるひ モカ")
    assert reading in guarded.optional  # 读音里含着单独写出的名, 译文省掉读音仍不算丢名字


@pytest.mark.parametrize(
    ("text", "names", "lang"),
    [
        # 英文简介里括号注的日文名, 以及括号外顺带写的日文名
        ("Ena Satsuki (皋月 惠奈, Satsuki Ena, born 2002) is a Japanese AV actress from Chiba.", [], "en"),
        ("Ena Satsuki (さつき えな) is a Japanese AV actress who made her debut in 2020.", [], "en"),
        ("Ena Satsuki, formerly known as 皋月, is a Japanese AV actress who made her debut in 2020.", [], "en"),
        # 中文里只有本人名字是假名
        ("さつきえな(Ena Satsuki)出生于n/a。 三围: n/a，罩杯: D Cup，出道日期: 2021年07月。", ["さつきえな"], "zh"),
        ("皋月惠奈是出生于千叶县的日本AV女优。", [], "zh"),
        ("Ena Satsuki is an actress.", [], "en"),
        (JA, [], "ja"),
        # 去掉名字后没有假名, 但也没有简体字: 照旧按日文
        ("さつきえな、東京都出身。身長160cm。", ["さつきえな"], "ja"),
        # 名字之外的假名只在括号里 (事务所读音)
        ("さつきえな，别名：えな；出身于千叶县；所属事务所：ACT(アクト)", ["さつきえな", "えな"], "zh"),
        # 没有假名、只有一个简体专有字的短简介
        ("三围：B:86 / W:54 / H:84\n\n罩杯：E\n\n身高：163厘米\n\n出道：2022年9月8日", [], "zh"),
        ("2021 年出道的 AV 女演员。", [], "zh"),
        # 只有人名、数字、单位: 判不出 (无需翻译)
        ("月見伊織. 156cm / 35 - 25 - 35. 1995-08-29", [], None),
        # 日文异体字在 cp932 里, 不算中文证据
        ("髙橋 﨑山 身長160cm", [], None),
        # 名字之外还有假名
        ("さつきえなは围棋が趣味。", ["さつきえな"], "ja"),
        # 日文正文全在引号里、只剩字母缩写: 不算英文
        ("『はじめての撮影と二度目の撮影の記録』DVD", [], "ja"),
    ],
)
def test_text_language_mixed_scripts(text: str, names: list[str], lang: str | None) -> None:
    assert text_language(text, names) == lang


def test_still_source_language_ignores_annotations_and_titles() -> None:
    titles = "皋月惠奈（さつき えな）是日本AV女优。以『はじめてのさつえい ぎりぎりもざいく』转到エスワン。"
    assert not still_source_language(titles, "ja")
    assert still_source_language("さつき恵奈（皋月惠奈）は女優です。", "ja")
    assert still_source_language("「はじめまして、よろしくおねがいします」", "ja")  # 整段在引号里的看全文


@pytest.mark.asyncio
async def test_own_kana_name_in_chinese_bio_is_not_translated(repo: Repository) -> None:
    name = "さつきえな"
    text = f"{name}(Ena Satsuki)出生于n/a。 三围: n/a，罩杯: D Cup。"
    actor_id = await _actor(repo, name, text, url=None)
    translator = FakeTranslator()

    await _run(repo, translator, ActorOverviewTranslatePayload(actor_ids=[actor_id]))

    row = await _row(repo, actor_id)
    assert row is not None and row.source_lang == "zh" and row.status is not OverviewTranslationStatus.FAILED
    assert translator.calls == []


@pytest.mark.asyncio
async def test_mending_japanese_sentence_failure_only_fails_that_actor(repo: Repository) -> None:
    """(fork, Q361) 补译中文简介里整句日文时翻译抛错: 只记这一位失败, 同批其它演员照常完成."""
    bad_sentence = "彼女はとてもかわいいです。"
    bad_text = f"她是一名演员。{bad_sentence}"
    bad = await _actor(repo, "Bad", bad_text, url=WIKI_ZH)
    good = await _actor(repo, "Good", JA)

    class Raising(FakeTranslator):
        async def translate_overview(
            self, text: str, target: Language, *, use_cache: bool = True, glossary: Sequence[str] = ()
        ) -> str | None:
            if text == bad_sentence:
                raise RuntimeError("boom")
            return await super().translate_overview(text, target, use_cache=use_cache, glossary=glossary)

    res = await _run(repo, Raising(), ActorOverviewTranslatePayload(actor_ids=[bad, good]))

    assert res.success and res.result is not None
    assert (res.result.translated, res.result.failed) == (1, 1)
    assert any(line.startswith("Bad:") for line in res.result.failures)
    assert await _shown(repo, good) == ZH
    row = await _row(repo, bad)
    assert row is not None and row.status is OverviewTranslationStatus.FAILED and row.error_kind
    assert await _stored(repo, bad) == bad_text  # 原文不动


@pytest.mark.asyncio
async def test_names_still_altered_after_retry_are_asked_of_the_backup(repo: Repository) -> None:
    """(fork) 主用两次都没保住名字: 备用型号再译一次, 记实际作答的型号, 任务结果写明换过."""
    actor_id = await _names_setup(repo)
    calls: list[str] = []

    def model(name: str, output: str) -> FunctionModel:
        def respond(_messages: list[ModelMessage], _info: AgentInfo) -> ModelResponse:
            calls.append(name)
            return ModelResponse(parts=[TextPart(output)])

        return FunctionModel(respond, model_name=name)

    translator = LLMTranslator(
        model("main", "水谷蔚是玛当劳专属女优。曾与斋藤麻里奈合作。千叶县出身。"),
        rate_limit=1000,
        backup=Backup(model("spare", "⟦T1⟧是Madonna的专属女优。曾与⟦T2⟧合作。千叶县出身。"), "spare"),
    )

    handler = ActorOverviewTranslateHandler(repo, _hot(), translator)
    res = await handler.handle(ActorOverviewTranslatePayload(actor_ids=[actor_id]))

    assert res.result is not None and (res.result.translated, res.result.failed) == (1, 0)
    assert calls == ["main", "main", "spare"]
    row = await _row(repo, actor_id)
    assert row is not None and row.model == "spare"
    assert res.result.note == "改用备用型号 1 次（备用答出 1 次）"


class EchoTranslator(FakeTranslator):
    """送什么回什么."""

    async def translate_overview(
        self, text: str, target: Language, *, use_cache: bool = True, glossary: list[str] | None = None
    ) -> str | None:
        self.calls.append((text, use_cache))
        return text


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("overview", "accepted"),
    [
        ("広瀬えりか(L-Promotion)→広瀬えりか(GIRFY)", True),
        ("広瀬えりか(L-Promotion)→さくらもも(GIRFY)", False),
    ],
)
async def test_unchanged_text_with_only_own_names_in_kana_is_not_a_failure(
    repo: Repository, overview: str, accepted: bool
) -> None:
    """Q480 例外: 经历之类去掉本人名字后没有假名的原文, 原样返回不记失败."""
    actor_id = await _actor(repo, "広瀬えりか", overview)
    translator = EchoTranslator()

    res = await _run(repo, translator, ActorOverviewTranslatePayload(actor_ids=[actor_id], force_lang="ja"))

    assert translator.calls
    assert res.result is not None and (res.result.translated, res.result.failed) == (int(accepted), int(not accepted))


@pytest.mark.asyncio
async def test_rejected_backup_answer_does_not_name_the_record(repo: Repository) -> None:
    """(fork) 备用先答了一份被拒 (丢人名) 的, 主用第二次答对: 记录写主用; 备用只问一次."""
    actor_id = await _names_setup(repo)
    calls: list[str] = []
    good = "⟦T1⟧是Madonna的专属女优。曾与⟦T2⟧合作。千叶县出身。"
    replies = {"main": ["抱歉，我无法翻译这段内容。", good], "spare": ["水谷蔚是玛当劳专属女优。千叶县出身。"]}

    def model(name: str) -> FunctionModel:
        def respond(_messages: list[ModelMessage], _info: AgentInfo) -> ModelResponse:
            calls.append(name)
            return ModelResponse(parts=[TextPart(replies[name].pop(0) if len(replies[name]) > 1 else replies[name][0])])

        return FunctionModel(respond, model_name=name)

    translator = LLMTranslator(model("main"), rate_limit=1000, backup=Backup(model("spare"), "spare"))
    handler = ActorOverviewTranslateHandler(repo, _hot(), translator)
    res = await handler.handle(ActorOverviewTranslatePayload(actor_ids=[actor_id]))

    assert res.result is not None and (res.result.translated, res.result.failed) == (1, 0)
    assert calls == ["main", "spare", "main"]
    row = await _row(repo, actor_id)
    assert row is not None and row.model == "main"


@pytest.mark.parametrize("limit", [2, 4])
@pytest.mark.asyncio
async def test_japanese_finishes_before_romanized_starts(repo: Repository, limit: int) -> None:
    """(Q597) 日英混排的一批: 日文的简介与介绍全做完才开始英文的, 主模型 / 英译模型只换一次."""
    events: list[tuple[str, str]] = []

    class Recording(FakeTranslator):
        async def translate_overview(
            self, text: str, target: Language, *, use_cache: bool = True, glossary: Sequence[str] = ()
        ) -> str | None:
            lang = "en" if is_romanized(text) else "ja"
            events.append(("start", lang))
            await asyncio.sleep(0.05 if lang == "ja" else 0)
            events.append(("end", lang))
            return ZH

    ids = []
    for i in range(6):
        english = i % 2 == 1
        text = (
            f"She is a Japanese actress number {i} from Tokyo."
            if english
            else f"女優{i}は東京都出身。多くの作品に出演した。"
        )
        ids.append(await _actor(repo, f"Mix{i}", text, url=None))
        actor = await repo.get_actor(ids[-1])
        assert actor is not None
        actor.tagline = f"Popular idol number {i}" if english else f"人気の清楚系女優その{i}です。"
        await repo.save_actor(actor)

    hot = _hot()
    hot.llm.max_concurrency = limit
    await ActorOverviewTranslateHandler(repo, hot, Recording()).handle(ActorOverviewTranslatePayload())

    first_english = events.index(("start", "en"))
    assert {lang for _, lang in events[:first_english]} == {"ja"}
    assert {lang for _, lang in events[first_english:]} == {"en"}
    assert len(events) == 24


@pytest.mark.asyncio
async def test_english_bio_with_kanji_name_joins_the_romanized_pass(repo: Repository) -> None:
    """(Q597) 分遍看送翻译的文字: 英文正文夹汉字名的, 换完占位符是罗马字, 归英文那一遍, 模型只换一次."""
    sent: list[str] = []

    class Recording(FakeTranslator):
        async def translate_overview(
            self, text: str, target: Language, *, use_cache: bool = True, glossary: Sequence[str] = ()
        ) -> str | None:
            lang = "en" if is_romanized(text) else "ja"
            sent.append(lang)
            await asyncio.sleep(0.05 if lang == "ja" else 0)
            return ZH

    mixed = "Yume Mion (美音ゆめ, born in Tokyo) is a Japanese actress."
    assert not is_romanized(mixed)
    await _actor(repo, "美音ゆめ", mixed, url=None)
    for i in range(4):
        await _actor(repo, f"Ja{i}", f"女優{i}は東京都出身。多くの作品に出演した。", url=None)
    hot = _hot()
    hot.llm.max_concurrency = 2
    await ActorOverviewTranslateHandler(repo, hot, Recording()).handle(ActorOverviewTranslatePayload())

    first_english = sent.index("en")
    assert set(sent[:first_english]) == {"ja"}
    assert set(sent[first_english:]) == {"en"}


@pytest.mark.asyncio
async def test_single_actor_retry_chain_waits_between_retries(
    repo: Repository, monkeypatch: pytest.MonkeyPatch
) -> None:
    """(Q599, R-25) 一位演员一直不合格: 相邻两次重试隔 30-300 秒, 试满后不再排."""
    now = [1000.0]
    monkeypatch.setattr(actor_overview_backoff, "_clock", lambda: now[0])
    text = "女優は東京都出身。多くの作品に出演した。"
    actor_id = await _actor(repo, "Bad", text, url=None)
    translator = FakeTranslator({text: text})  # 原样抄回: 不合格
    payload = ActorOverviewTranslatePayload(actor_ids=[actor_id])
    hold = TranslationHold()
    waits: list[float] = []
    while True:
        res = await _run(repo, translator, payload)
        retry = next((f for f in res.followups or [] if f.key.startswith("actor-overview-retry")), None)
        if retry is None:
            break
        waited = 0.0
        while hold.active():
            now[0] += 0.5
            waited += 0.5
            assert waited <= 300
        waits.append(waited)
        payload = ActorOverviewTranslatePayload.model_validate(retry.payload)

    # 首次到第 1 次重试之间只失败过一次, 不算连续
    assert waits == [0, 30, 60]


@pytest.mark.asyncio
async def test_flawed_retries_wait_before_running_again(repo: Repository) -> None:
    """(Q599, R-25) 连续不合格起, 排队的重译任务暂缓认领; 有一个合格就清零."""
    ids = [await _actor(repo, f"Bad{i}", f"女優{i}は東京都出身。多くの作品に出演した。", url=None) for i in range(3)]
    translator = FakeTranslator(
        {
            f"女優{i}は東京都出身。多くの作品に出演した。": f"女優{i}は東京都出身。多くの作品に出演した。"
            for i in range(3)
        }
    )  # 原样抄回: 不合格
    res = await _run(repo, translator, ActorOverviewTranslatePayload(actor_ids=ids))
    [retry] = [f for f in res.followups or [] if f.key.startswith("actor-overview-retry")]
    await repo.create_task(retry.task_type, retry.payload, priority=retry.priority)
    hold = TranslationHold()
    assert hold.active()
    assert await repo.claim_next_task(skip_translation_retries=hold.active()) is None
    actor_overview_backoff.record(True)
    assert not hold.active()
    assert await repo.claim_next_task(skip_translation_retries=hold.active()) is not None


@pytest.mark.asyncio
async def test_q597_english_submitted_first_still_waits_for_japanese(repo: Repository) -> None:
    """Q597: 点名顺序英文在前、并发 1, 仍是日文先做."""
    english = await _actor(repo, "En", EN, url=None)
    japanese = await _actor(repo, "Ja", JA, url=None)
    translator = FakeTranslator()
    hot = _hot()
    hot.llm.max_concurrency = 1

    await ActorOverviewTranslateHandler(repo, hot, translator).handle(
        ActorOverviewTranslatePayload(actor_ids=[english, japanese])
    )

    assert [is_romanized(text) for text, _ in translator.calls] == [False, True]


@pytest.mark.asyncio
async def test_q599_consecutive_flawed_actors_hold_the_retry(repo: Repository) -> None:
    """Q599: 两位连着不合格, 重译任务暂缓出队 (R-25)."""
    texts = [f"女優{i}は東京都出身。多くの作品に出演した。" for i in range(2)]
    ids = [await _actor(repo, f"Bad{i}", text, url=None) for i, text in enumerate(texts)]
    assert not TranslationHold().active()

    await _run(repo, FakeTranslator({t: t for t in texts}), ActorOverviewTranslatePayload(actor_ids=ids))

    assert TranslationHold().active()


@pytest.mark.asyncio
async def test_q361_mending_error_keeps_the_batch_result_successful(repo: Repository) -> None:
    """Q361: 一位补译抛错, 任务仍成功, 失败只记这一位."""
    bad = await _actor(repo, "Bad", "她是一名演员。彼女はとてもかわいいです。", url=WIKI_ZH)
    translator = FakeTranslator({})
    translator.raises = RuntimeError("boom")

    res = await _run(repo, translator, ActorOverviewTranslatePayload(actor_ids=[bad]))

    assert res.success and res.result is not None and res.result.failed == 1
