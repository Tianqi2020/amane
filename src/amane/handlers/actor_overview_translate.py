"""演员简介翻译: 把站点抓来的原文翻成目标语言, 原文与译文分层存放, 不重新抓取.

分层 (用户 2026-12-09 定): 站点原文是第一层, 连同来源站与抓取时间原样存进 ``actor_overview_translations``,
不被译文覆盖; 译文是第二层, 与模型、提示词摘要、翻译时间、成败一起记在同一行; ``Actor.overview`` 是由它派生的
显示值 (翻译成功取译文, 否则取原文). 演员刮削 (``actor_scrape``) 每次把站点原文写进 ``overview``, 本任务随后
把它换回译文: 原文没变且已有译文时直接沿用译文, 不再请求大模型.

走影片简介同一个翻译器实例 (``Translator``): 并发上限 (``llm.max_concurrency``)、限速、单次请求超时与「失败自动
重试一次」都是它的, 所以本机 Ollama 的显存按整个应用算, 与影片翻译、刮削互不抢占. 本任务按演员串行处理.
"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import TYPE_CHECKING

import structlog

from ..db.models import ActorOverviewTranslation, OverviewTranslationStatus, TaskType
from ..enums import ActorField, Language, MetadataField
from ..llm.failures import TranslationFailureKind, collect_failures
from ..llm.protocol import OverviewTranslator
from ..utils.language import needs_llm_translation
from ..utils.text import normalize_long_text
from .models import ActorOverviewTranslatePayload, ActorOverviewTranslateResult
from .protocol import FollowupTask, TaskHandler, TaskResult

if TYPE_CHECKING:
    from ..config import HotSettings
    from ..db.models import Actor
    from ..db.repository import Repository
    from ..llm import Translator
    from .hot_source import HotSource

logger = structlog.get_logger()

__all__ = ["ActorOverviewTranslateHandler", "overview_translate_followups"]

_FAILURES_LIMIT = 50


def overview_translate_followups(actor_id: int, overview: str | None, hot: HotSettings) -> list[FollowupTask]:
    """演员刮削成功后的翻译后继: 简介非空、翻译已启用且简介需要翻译时入队一条; 否则空. 供 ``actor_scrape`` 调用."""
    target = hot.scraping.field_language.get(MetadataField.PLOT)
    if (
        not overview
        or target is None
        or not hot.llm.enabled
        or not hot.llm.api_key
        or MetadataField.PLOT not in hot.llm.translate_fields
        or not needs_llm_translation(overview, target)
    ):
        return []
    return [
        FollowupTask(
            key=f"actor-overview-translate:{actor_id}",
            task_type=TaskType.ACTOR_OVERVIEW_TRANSLATE,
            payload=ActorOverviewTranslatePayload(actor_ids=[actor_id]).model_dump(mode="json"),
            priority=0,
        )
    ]


def _source_of(actor: Actor) -> tuple[str | None, str | None]:
    """简介的来源站与该站快照的抓取时间 (取自 ``field_sources`` 与 ``raw``)."""
    site = (actor.field_sources or {}).get(str(ActorField.OVERVIEW))
    snapshot = (actor.raw or {}).get(site) if site else None
    fetched = snapshot.get("fetched_at") if isinstance(snapshot, dict) else None
    return site, fetched if isinstance(fetched, str) else None


class ActorOverviewTranslateHandler(TaskHandler[ActorOverviewTranslatePayload, ActorOverviewTranslateResult]):
    def __init__(
        self,
        repo: Repository,
        hot: HotSettings,
        translator: Translator | None,
        *,
        hot_source: HotSource | None = None,
    ) -> None:
        super().__init__(payload_t=ActorOverviewTranslatePayload, result_t=ActorOverviewTranslateResult)
        self._repo = repo
        self._hot = hot
        self._translator = translator
        self._hot_source = hot_source

    def _settings(self) -> tuple[HotSettings, Translator | None]:
        if self._hot_source is not None:
            return self._hot_source.hot(), self._hot_source.translator()
        return self._hot, self._translator

    async def handle(self, payload: ActorOverviewTranslatePayload) -> TaskResult[ActorOverviewTranslateResult]:
        hot, translator = self._settings()
        target = hot.scraping.field_language.get(MetadataField.PLOT)
        if target is None:
            return TaskResult(success=False, error="没有设置简介的目标语言 (scraping.field_language)")
        if translator is None:
            return TaskResult(success=False, error="翻译器不可用: 大模型翻译未启用或没有配置密钥")
        if not isinstance(translator, OverviewTranslator):
            return TaskResult(success=False, error="当前翻译器不支持演员简介")

        ids = await self._repo.list_overview_translate_candidates(
            actor_ids=payload.actor_ids or None, include_done=payload.force
        )
        result = ActorOverviewTranslateResult(requested=len(ids))
        total = len(ids)
        for done, actor_id in enumerate(ids, start=1):
            # 每个演员前重取设置与翻译器: 任务跑得久, 期间可能改了模型或提示词.
            hot, translator = self._settings()
            target = hot.scraping.field_language.get(MetadataField.PLOT) or target
            if translator is None or not isinstance(translator, OverviewTranslator):
                result.failed += 1
                self._note_failure(result, str(actor_id), "翻译器不可用")
                continue
            await self._one(actor_id, translator, hot, target, result, force=payload.force)
            await self.report_progress(done, total, f"actor {actor_id}")
        logger.info(
            "actor overview translate done",
            requested=result.requested,
            translated=result.translated,
            skipped=result.skipped,
            failed=result.failed,
            unchanged=result.unchanged,
        )
        return TaskResult(success=True, result=result)

    async def _one(
        self,
        actor_id: int,
        translator: OverviewTranslator,
        hot: HotSettings,
        target: Language,
        result: ActorOverviewTranslateResult,
        *,
        force: bool,
    ) -> None:
        actor = await self._repo.get_actor(actor_id)
        current = actor.overview if actor is not None else None
        overview = normalize_long_text(current)
        if actor is None or current is None or not overview:
            result.unchanged += 1
            return
        row = (await self._repo.get_overview_translations([actor_id])).get(actor_id)

        # 简介已是译文: 无事可做 (重新翻译时以记录里的原文为准重做).
        if row is not None and overview == row.translated_text and row.status is OverviewTranslationStatus.OK:
            if not force:
                result.unchanged += 1
                return
            source, site, fetched = row.source_text, row.source_site, row.source_fetched_at
        elif row is not None and overview == row.source_text:
            source, site, fetched = row.source_text, row.source_site, row.source_fetched_at
        else:
            # 简介是刮削刚写进来的 (或用户手改后的) 新原文.
            source = overview
            site, fetched = _source_of(actor)

        base = ActorOverviewTranslation(
            actor_id=actor_id,
            status=OverviewTranslationStatus.SKIPPED,
            source_text=source,
            source_site=site,
            source_fetched_at=fetched,
            target_lang=target,
        )
        if not needs_llm_translation(source, target):
            # 已是目标语言 (中文) 或不含可翻译文字: 不翻, 简介就是原文.
            saved = await self._repo.save_overview_translation(
                actor_id, expected_overview=current, record=base, display=source
            )
            if saved:
                result.skipped += 1
            else:
                result.unchanged += 1
            return

        digest = translator.overview_prompt_digest(target)
        # 原文没变且上次已翻成: 沿用译文 (提示词变了的重新翻译才重做), 不再请求大模型.
        if (
            row is not None
            and not force
            and row.status is OverviewTranslationStatus.OK
            and row.translated_text
            and row.source_text == source
            and row.target_lang == target
            and row.prompt_digest == digest
        ):
            base.status = OverviewTranslationStatus.OK
            base.translated_text = row.translated_text
            base.model, base.prompt_digest, base.translated_at = row.model, row.prompt_digest, row.translated_at
            saved = await self._repo.save_overview_translation(
                actor_id, expected_overview=current, record=base, display=row.translated_text
            )
            if saved:
                result.translated += 1
            else:
                result.unchanged += 1
            return

        with collect_failures() as recorder:
            try:
                translated = await translator.translate_overview(source, target, use_cache=not force)
            except Exception as exc:
                logger.warning("actor overview translation raised", actor_id=actor_id, error=str(exc))
                translated = None
        translated = normalize_long_text(translated)
        base.model = hot.llm.model
        base.prompt_digest = digest
        base.attempts = 1
        base.translated_at = datetime.now(UTC)
        if translated:
            base.status = OverviewTranslationStatus.OK
            base.translated_text = translated
            display = translated
            result.translated += 1
        else:
            base.status = OverviewTranslationStatus.FAILED
            event = recorder.failures[-1] if recorder.failures else None
            base.error_kind = str(event.kind if event else TranslationFailureKind.OTHER)
            base.error_status_code = event.status_code if event else None
            display = source  # 失败: 简介保留原文
            result.failed += 1
            self._note_failure(result, actor.name, base.error_kind)
        saved = await self._repo.save_overview_translation(
            actor_id, expected_overview=current, record=base, display=display
        )
        if not saved:
            # 翻译期间简介被改动 (又一次刮削或用户编辑): 这次结果作废, 以最新的为准.
            if base.status is OverviewTranslationStatus.OK:
                result.translated -= 1
            else:
                result.failed -= 1
            result.unchanged += 1

    @staticmethod
    def _note_failure(result: ActorOverviewTranslateResult, name: str, reason: str) -> None:
        if len(result.failures) < _FAILURES_LIMIT:
            result.failures.append(f"{name}: {reason}")
