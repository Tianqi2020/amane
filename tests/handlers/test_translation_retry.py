"""(fork) 简介译文不合格: 重译排到刮削队列的队尾, 每次只问模型一次, 最多 3 次; 库里已有的中文简介不被日文原文盖掉."""

from __future__ import annotations

from collections.abc import AsyncGenerator
from pathlib import Path
from typing import TYPE_CHECKING

import pytest
import pytest_asyncio
from pydantic_ai.exceptions import ModelHTTPError
from pydantic_ai.messages import ModelMessage, ModelResponse, TextPart
from pydantic_ai.models.function import AgentInfo, FunctionModel

from amane.config import HotSettings
from amane.db.repo_types import WriteMode
from amane.enums import Language, MetadataField
from amane.handlers import RecomputeHandler, RecomputePayload, ScrapeHandler, ScrapePayload
from amane.handlers.models import CacheKind, PlotOutcome, ScrapePart
from amane.handlers.protocol import FollowupTask
from amane.handlers.rule_rerun import ADOPT_PRIORITY
from amane.handlers.translation_retry import MAX_RETRIES, mostly_chinese, plot_outcome, retry_followups
from amane.lineage import runtime as lineage_runtime
from amane.lineage.store import LineageStore
from amane.llm.cache import TranslationCache
from amane.llm.failures import FailureEvent, TranslationFailureKind, TranslationRecorder
from amane.llm.stand_in import current_turn
from amane.llm.translator import LLMTranslator
from amane.observability.recorder import _recorder_ctx
from amane.parsing import ContentType
from amane.sources import runtime as sources_runtime
from amane.sources.store import SourcesStore
from tests.aggregate.moon_data import NUMBER, yonaka
from tests.handlers.sandbox_support import Factory, hot

if TYPE_CHECKING:
    from amane.db.repository import Repository
    from amane.media import ResourceStore

PLOT = "松本いちかは終電を逃した夜、幼なじみと再会する。二人は朝まで駅のホームで語り合うのだった。"
GOOD = "⟦T1⟧在错过末班车的夜晚与青梅竹马重逢，两人在车站月台上一直聊到天亮。"
GOOD_STORED = GOOD.replace("⟦T1⟧", "松本いちか")
ALTERED = "松本一花在错过末班车的夜晚与青梅竹马重逢，两人在车站月台上一直聊到天亮。"
RESIDUE = "⟦T1⟧在错过末班车的夜晚与青梅竹马重逢，两人在ホームで語り合う聊到天亮。"
RESIDUE_STORED = RESIDUE.replace("⟦T1⟧", "松本いちか")


class Script:
    """按顺序答复的模型; 异常则抛出; 答完了还问就失败."""

    def __init__(self) -> None:
        self.replies: list[str | Exception] = []
        self.calls = 0
        self.turns: list[int] = []

    def respond(self, messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
        self.calls += 1
        self.turns.append(current_turn())
        reply = self.replies.pop(0)
        if isinstance(reply, Exception):
            raise reply
        return ModelResponse(parts=[TextPart(reply)])

    def expect(self, *replies: str | Exception) -> None:
        assert self.replies == []
        self.replies, self.calls = list(replies), 0


class Rig:
    def __init__(self, repo: Repository, store: ResourceStore, cache: TranslationCache) -> None:
        self.repo = repo
        self.script = Script()
        self.cfg = cfg = hot(["dmm"])
        cfg.scraping.field_language = {MetadataField.PLOT: Language.ZH_CN}
        cfg.llm.translate_fields = [MetadataField.PLOT]
        self.scrape = ScrapeHandler(
            repo=repo,
            factory=Factory({"dmm": yonaka(plot=PLOT)}),
            resource_store=store,
            pipeline_config=cfg,
            translator=LLMTranslator(FunctionModel(self.script.respond), cache, rate_limit=1000),
        )

    async def run(
        self, payload: ScrapePayload | FollowupTask, *replies: str | Exception
    ) -> tuple[PlotOutcome | None, str | None]:
        """跑一次刮削; 答复必须正好用完. 返回 (结论, 库里的简介), 后继里的重译留在 ``retries``."""
        self.script.expect(*replies)
        if isinstance(payload, FollowupTask):
            payload = ScrapePayload.model_validate(payload.payload)
        result = await self.scrape.handle(payload)
        assert result.success and result.result is not None and result.result.metadata_id is not None
        assert self.script.replies == []
        self.retries = [f for f in result.followups if f.key.startswith("translation-retry:")]
        meta = await self.repo.get_metadata(result.result.metadata_id)
        assert meta is not None
        self.metadata_id = result.result.metadata_id
        return result.result.plot_outcome, meta.plot


@pytest_asyncio.fixture
async def rig(repo: Repository, resource_store: ResourceStore, tmp_path: Path) -> AsyncGenerator[Rig]:
    lineage, sources = LineageStore(tmp_path / "lineage.db"), SourcesStore(tmp_path / "sources.db")
    cache = TranslationCache(tmp_path / "translations.db")
    lineage_runtime.set_store(lineage)
    sources_runtime.set_store(sources)
    token = _recorder_ctx.set(None)
    yield Rig(repo, resource_store, cache)
    _recorder_ctx.reset(token)
    lineage_runtime.set_store(None)
    sources_runtime.set_store(None)
    await lineage.close()
    await sources.close()
    await cache.close()


FIRST = ScrapePayload(number=NUMBER, content_type=ContentType.CENSORED)


@pytest.mark.asyncio
async def test_altered_names_are_retried_once_per_task_until_good(rig: Rig) -> None:
    assert await rig.run(FIRST, ALTERED, ALTERED) == (PlotOutcome.NAMES_ALTERED, PLOT)
    (first,) = rig.retries
    assert first.key == f"translation-retry:{rig.metadata_id}" and first.priority < ADOPT_PRIORITY
    payload = ScrapePayload.model_validate(first.payload)
    assert payload.parts == {ScrapePart.translation} and payload.no_organize and payload.translation_retry == 1

    assert await rig.run(first, ALTERED) == (PlotOutcome.NAMES_ALTERED, PLOT)  # 每个重译任务只问一次
    (second,) = rig.retries
    assert second.payload["translation_retry"] == 2
    assert await rig.run(second, GOOD) == (PlotOutcome.OK, GOOD_STORED)
    assert rig.retries == []
    assert await rig.run(second) == (None, GOOD_STORED)  # 已经译好: 多余的重译任务不再问模型


@pytest.mark.asyncio
async def test_retries_stop_after_the_limit(rig: Rig) -> None:
    await rig.run(FIRST, ALTERED, ALTERED)
    for number in range(1, MAX_RETRIES + 1):
        (task,) = rig.retries
        assert task.payload["translation_retry"] == number
        assert (await rig.run(task, ALTERED))[0] is PlotOutcome.NAMES_ALTERED
    assert rig.retries == []
    assert len(set(rig.script.turns)) == len(rig.script.turns) == 2 + MAX_RETRIES  # 每次再问换一个替身名


@pytest.mark.asyncio
async def test_leftover_japanese_is_retried_and_never_replaced_by_the_source(rig: Rig) -> None:
    assert await rig.run(FIRST, RESIDUE, RESIDUE) == (PlotOutcome.RESIDUE, RESIDUE_STORED)
    (first,) = rig.retries
    # 重译改坏了人名: 留着上一份夹着几个假名的中文, 不退回日文
    assert await rig.run(first, ALTERED) == (PlotOutcome.RESIDUE, RESIDUE_STORED)
    (second,) = rig.retries
    assert await rig.run(second, GOOD) == (PlotOutcome.OK, GOOD_STORED)


@pytest.mark.asyncio
async def test_forced_retranslation_that_fails_keeps_the_stored_chinese(rig: Rig) -> None:
    await rig.run(FIRST, RESIDUE, RESIDUE)
    forced = FIRST.model_copy(update={"use_cache": set()})
    assert await rig.run(forced, ALTERED, ALTERED) == (PlotOutcome.NAMES_ALTERED, RESIDUE_STORED)
    assert len(rig.retries) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("error", [ModelHTTPError(502, "m"), TimeoutError("slow"), ConnectionError("refused")])
async def test_unavailable_service_never_replaces_the_stored_chinese(rig: Rig, error: Exception) -> None:
    """服务没给出译文: 库里有中文的留着并排队尾重译 (简介没有假名, 空闲时的自动重译找不到它); 没有中文的照旧保留原文, 不排."""
    assert await rig.run(FIRST, error, error) == (None, PLOT)
    assert rig.retries == []
    await rig.run(FIRST, RESIDUE, RESIDUE)
    forced = FIRST.model_copy(update={"use_cache": {CacheKind.metadata}, "parts": {ScrapePart.translation}})
    assert await rig.run(forced, error, error) == (PlotOutcome.UNAVAILABLE, RESIDUE_STORED)
    (retry,) = rig.retries
    assert await rig.run(retry, GOOD) == (PlotOutcome.OK, GOOD_STORED)


GOOD_AGAIN = "错过末班车的夜晚，⟦T1⟧与青梅竹马重逢，两人在月台上一直聊到天亮。"
GOOD_AGAIN_STORED = GOOD_AGAIN.replace("⟦T1⟧", "松本いちか")


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("rejected", "outcome"),
    [
        ([ALTERED, ALTERED], PlotOutcome.NAMES_ALTERED),
        ([PLOT, PLOT], PlotOutcome.INVALID_OUTPUT),
        ([TimeoutError("slow")] * 2, PlotOutcome.UNAVAILABLE),
    ],
)
async def test_retry_of_a_forced_retranslation_asks_the_model_even_if_the_stored_plot_is_fine(
    rig: Rig, rejected: list[str | Exception], outcome: PlotOutcome
) -> None:
    """要求重译而没译好: 库里的旧译文合格也得再问模型, 不能沿用旧译文就算重译过."""
    assert await rig.run(FIRST, GOOD) == (PlotOutcome.OK, GOOD_STORED)
    forced = FIRST.model_copy(update={"use_cache": {CacheKind.metadata}, "parts": {ScrapePart.translation}})
    assert await rig.run(forced, *rejected) == (outcome, GOOD_STORED)
    (retry,) = rig.retries
    assert await rig.run(retry, GOOD_AGAIN) == (PlotOutcome.OK, GOOD_AGAIN_STORED)


@pytest.mark.asyncio
async def test_retry_only_asks_for_the_plot(rig: Rig) -> None:
    rig.cfg.scraping.field_language[MetadataField.TITLE] = Language.ZH_CN
    rig.cfg.llm.translate_fields = [MetadataField.TITLE, MetadataField.PLOT]
    await rig.run(FIRST, "旧标题", GOOD)
    forced = FIRST.model_copy(update={"use_cache": {CacheKind.metadata}, "parts": {ScrapePart.translation}})
    assert (await rig.run(forced, "新标题", *[TimeoutError("slow")] * 2))[0] is PlotOutcome.UNAVAILABLE
    (retry,) = rig.retries
    assert await rig.run(retry, GOOD_AGAIN) == (PlotOutcome.OK, GOOD_AGAIN_STORED)
    meta = await rig.repo.get_metadata(rig.metadata_id)
    assert meta is not None and meta.title is not None and "新标题" in meta.title


@pytest.mark.asyncio
async def test_not_queued_offline_or_when_the_plot_is_locked(rig: Rig) -> None:
    await rig.run(FIRST, RESIDUE, RESIDUE)
    offline = FIRST.model_copy(update={"offline": True})
    assert await rig.run(offline) == (None, RESIDUE_STORED)
    assert rig.retries == []
    await rig.repo.update_metadata(rig.metadata_id, mode=WriteMode.MANUAL, plot="手写的简介")
    outcome, plot = await rig.run(FIRST)  # 锁定的简介不发给模型
    assert (outcome, plot, rig.retries) == (None, "手写的简介", [])


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("adopt", "model", "replies", "queued"),
    [
        (True, True, [ALTERED], 1),
        (True, True, [GOOD], 0),
        (False, True, [ALTERED], 0),  # 只预览的重算不排写库的任务
        (True, False, [], 0),  # 只读缓存: 没问过模型
    ],
)
async def test_model_recompute_queues_retries_for_its_bad_films(
    rig: Rig, adopt: bool, model: bool, replies: list[str], queued: int
) -> None:
    await rig.run(FIRST, ALTERED, ALTERED)
    handler = RecomputeHandler(rig.repo, rig.scrape, lambda: HotSettings().rating)
    rig.script.expect(*replies)
    done = await handler.handle(
        RecomputePayload(scope="all", max_per_second=200, allow_model_calls=model, adopt_differs=adopt)
    )
    assert done.success and done.result is not None and rig.script.replies == []
    retries = [f for f in done.followups if f.key.startswith("translation-retry:")]
    assert len(retries) == done.result.translation_retries == queued
    assert all(ScrapePayload.model_validate(f.payload).translation_retry == 1 for f in retries)


PLOT_FIELD, TITLE_FIELD = MetadataField.PLOT, MetadataField.TITLE


@pytest.mark.parametrize(
    ("failures", "answered", "residue", "kept", "failed", "expected"),
    [
        ([], set(), False, False, [], None),  # 缓存命中 / 不用翻译
        ([], {PLOT_FIELD}, False, False, [], PlotOutcome.OK),
        ([], {TITLE_FIELD}, False, False, [], None),  # 只译了标题
        ([], {PLOT_FIELD}, True, False, [], PlotOutcome.RESIDUE),
        ([(PLOT_FIELD, "names_altered")], {PLOT_FIELD}, False, True, ["plot"], PlotOutcome.NAMES_ALTERED),
        ([(PLOT_FIELD, "invalid_output")], set(), False, False, ["plot"], PlotOutcome.INVALID_OUTPUT),
        ([(PLOT_FIELD, "unreachable")], set(), False, False, ["plot"], None),  # 简介仍是原文: 恢复后由自动重译负责
        ([(PLOT_FIELD, "timeout")], set(), False, True, ["plot"], PlotOutcome.UNAVAILABLE),
        ([(TITLE_FIELD, "invalid_output")], {PLOT_FIELD}, False, False, ["title"], PlotOutcome.OK),
    ],
)
def test_plot_outcome(
    failures: list[tuple[MetadataField, str]],
    answered: set[MetadataField],
    residue: bool,
    kept: bool,
    failed: list[str],
    expected: PlotOutcome | None,
) -> None:
    recorder = TranslationRecorder(
        failures=[FailureEvent(field, TranslationFailureKind(kind)) for field, kind in failures],
        successes=len(answered),
        answered=answered,
        plot_residue=residue,
        plot_kept=kept,
    )
    assert plot_outcome(recorder, failed) is expected


@pytest.mark.parametrize(
    ("outcome", "retried", "expected"),
    [
        (None, 0, None),
        (PlotOutcome.OK, 0, None),
        (PlotOutcome.RESIDUE, 0, 1),
        (PlotOutcome.INVALID_OUTPUT, MAX_RETRIES - 1, MAX_RETRIES),
        (PlotOutcome.NAMES_ALTERED, MAX_RETRIES, None),
        (PlotOutcome.NAMES_ALTERED, MAX_RETRIES + 5, None),
    ],
)
def test_retry_followups_limit(outcome: PlotOutcome | None, retried: int, expected: int | None) -> None:
    tasks = retry_followups(
        outcome, metadata_id=1, number="ABC-001", content_type=ContentType.CENSORED, variant="v", retried=retried
    )
    assert [t.payload["translation_retry"] for t in tasks] == ([] if expected is None else [expected])
    assert all(t.payload["variant"] == "v" for t in tasks)


@pytest.mark.parametrize(
    ("plot", "names", "expected"),
    [
        ("她在ホテル里等他，两人聊到天亮。", [], True),
        ("いちか和もなか在旅馆里重逢。", ["いちか", "もなか"], True),
        ("二人は朝まで語り合うのだった。", [], False),
        ("", [], False),
        ("いちか", ["いちか"], False),
        ("カタカナダケ", [], False),
    ],
)
def test_mostly_chinese(plot: str, names: list[str], expected: bool) -> None:
    assert mostly_chinese(plot, names) is expected
