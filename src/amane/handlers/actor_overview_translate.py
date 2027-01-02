"""演员简介翻译: 只翻译、不重新抓取. 原文与译文分层存放 (用户 2026-12-10 定的数据三层).

- 第一层 ``Actor.overview`` 只存站点原文 (或用户手写并加锁的文字), 本任务从不改它.
- 第二层译文按 ``(actor_id, 原文哈希)`` 存进 ``actor_overview_translations``, 带模型、提示词摘要、时间与状态.
- 显示值由 ``db/actor_overview.py::display_overview`` 计算: 译文对应当前原文且 ``ok`` 才显示译文.

来源语言以来源为主: 维基快照的网址主机名就是语言版本 (zh 版不翻译, 只做简繁转换, 其中夹的假名不是日文简介),
网址没有语言时才看字符证据; 判不出的不送翻译. 手动指定 (``force_lang``) 可覆盖.
走影片简介同一个翻译器实例 (并发上限、限速、请求超时与失败重试一次都是它的). (fork) 任务内同时处理 ``llm.max_concurrency`` 个演员,
在途请求数仍由翻译器的并发名额把关 (本机模型的显存按整个应用算); 任务类型另受 ``worker.type_concurrency`` 限制为 1.

专名保护 (Q139/Q136③): 模型会把假名人名改成编造的汉字. 翻译前建术语表 (本人展示名与全部别名, 简介里出现的库内其他演员名 /
别名与片商、系列名), 把原文里的这些名字换成占位符送翻译, 译后还原并核对; 占位符丢失或术语表名字没有原样出现在译文里,
重试一次 (跳过缓存), 仍不合格记 failed (``names_altered``), 不入库. 简繁转换在还原之前做, 还原的名字不经转换 (斎藤 不变 斋藤).
"""

from __future__ import annotations

import asyncio
from collections.abc import Coroutine, Sequence
from contextlib import nullcontext
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any

import structlog

from ..db.actor_overview import OverviewSource, display_overview, overview_source, source_hash, strip_annotations
from ..db.models import ActorOverviewTranslation, ActorTaglineTranslation, OverviewTranslationStatus, TaskType
from ..enums import Language, MetadataField
from ..llm.failures import TranslationFailureKind, classify_exception, collect_failures
from ..llm.fallback import collect_fallbacks  # (fork)
from ..llm.protocol import OverviewTranslator
from ..llm.retry_backoff import actor_overview_backoff  # (fork)
from ..llm.stand_in import assign_roles, playing
from ..llm.term_guard import GuardedText, protect, unromanized_glossary
from ..llm.translation_check import (
    CHECK_PREFIX,
    check_translation,
    issue_summary,
    japanese_sentences,
    opening_readings,
    restore_reading,
    severity,
)
from ..llm.translator import (
    LATEST_STRATEGY,
    LLMTranslator,
    answering_models,
    asking_backup,
    asking_from,
    keeping_names,
    only_names_have_kana,
    translating_for,
)
from ..parsing.bio_template import rename_chain_only
from ..parsing.bio_text import intro_tagline
from ..utils import zhconv
from ..utils.language import has_han, has_kana, is_romanized, needs_llm_translation
from ..utils.refusal import is_translation_refusal
from .models import ActorOverviewTranslatePayload, ActorOverviewTranslateResult, ActorPushPayload
from .protocol import FollowupTask, TaskHandler, TaskResult
from .translate_terms import KnownNames, actor_terms

if TYPE_CHECKING:
    from ..config import HotSettings
    from ..db.repository import Repository
    from ..llm import Translator
    from .hot_source import HotSource

logger = structlog.get_logger()

__all__ = [
    "OVERVIEW_TRANSLATE_PRIORITY",
    "QUALITY_FAILURES",
    "RETRY_PRIORITY",
    "ActorOverviewTranslateHandler",
    "overview_translate_followups",
]

OVERVIEW_TRANSLATE_PRIORITY = -2
"""补译与演员刮削后继的优先级: 低于刮削、推送 (-1) 与一般任务, 不挤占它们."""

ROMANIZED_TRANSLATE_PRIORITY = OVERVIEW_TRANSLATE_PRIORITY - 1
"""(fork) 罗马字原文另用一个模型 (``llm.english_model``) 时再低一档: 日文的全部译完才轮到, 不然两种按入队先后交替, 本机服务来回换载模型."""

RETRY_PRIORITY = OVERVIEW_TRANSLATE_PRIORITY - 2
"""(fork) 译文有毛病的排到队尾再试."""
MAX_QUALITY_RETRIES = 3
QUALITY_FAILURES = frozenset({str(TranslationFailureKind.NAMES_ALTERED), str(TranslationFailureKind.INVALID_OUTPUT)})
"""(fork) 模型答了但不合格的失败 (连不上 / 超时 / 模型不存在不算): 没有可用译文时同样排队尾再试."""

_FAILURES_LIMIT = 50
_ZHCONV_DIGEST = "zhconv"
_ZH_LOCALE = {Language.ZH_CN: "zh-cn", Language.ZH_TW: "zh-tw"}
_TARGET_LANG_CODE = {Language.JP: "ja", Language.EN: "en"}


def overview_translate_followups(actor_id: int, overview: str | None, hot: HotSettings) -> list[FollowupTask]:
    """演员刮削成功后的翻译后继: 简介非空且翻译已启用时入队一条; 之后的推送由它在处理完后入队 (``push_after``)."""
    if (
        not overview
        or hot.scraping.field_language.get(MetadataField.PLOT) is None
        or not hot.llm.enabled
        or not hot.llm.api_key
        or MetadataField.PLOT not in hot.llm.translate_fields
    ):
        return []
    return [
        FollowupTask(
            key=f"actor-overview-translate:{actor_id}",
            task_type=TaskType.ACTOR_OVERVIEW_TRANSLATE,
            payload=ActorOverviewTranslatePayload(actor_ids=[actor_id], push_after=True).model_dump(mode="json"),
            priority=ROMANIZED_TRANSLATE_PRIORITY
            if hot.llm.english_model.strip() not in ("", hot.llm.model) and is_romanized(overview)
            else OVERVIEW_TRANSLATE_PRIORITY,
        )
    ]


def chinese_variant(text: str, target: Language) -> str:
    """中文文本转成目标变体 (简 / 繁与地区词); 目标不是中文或无变化时原样返回."""
    locale = _ZH_LOCALE.get(target)
    if locale is None or zhconv.issimp(text, full=True) is (target == Language.ZH_CN):
        return text
    return zhconv.convert(text, locale)


def still_source_language(translated: str, lang: str) -> bool:
    """译文是否仍像来源语言 (模型没翻): 日文看假名占比, 英文看有没有汉字; 译文里夹少量假名人名不算.

    (fork) 日文的占比不算括号注音与引号里的内容 (与 ``text_language`` 同口径): 作品名、读音照规矩保留原文. 整段都在里面的看全文."""
    if lang == "ja":
        body = strip_annotations(translated)
        if not any(has_han(ch) or has_kana(ch) for ch in body):
            body = translated
        kana = sum(1 for ch in body if has_kana(ch))
        han = sum(1 for ch in body if has_han(ch))
        return kana + han > 0 and kana / (kana + han) > 0.3
    if lang == "en":
        return not has_han(translated) and not has_kana(translated)
    return False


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
        unavailable: str | None = None
        if hot.scraping.field_language.get(MetadataField.PLOT) is None:
            unavailable = "没有设置简介的目标语言 (scraping.field_language)"
        elif translator is None:
            unavailable = "翻译器不可用: 大模型翻译未启用或没有配置密钥"
        elif not isinstance(translator, OverviewTranslator):
            unavailable = "当前翻译器不支持演员简介"
        if unavailable is not None:
            if payload.push_after and payload.actor_ids:
                # 演员刮削的后继: 翻译做不了也要把原文推上去 (推送本来排在翻译之后), 失败原因记在结果里.
                failed = ActorOverviewTranslateResult(requested=len(payload.actor_ids), failed=len(payload.actor_ids))
                failed.failures.append(unavailable)
                return TaskResult(
                    success=True, result=failed, followups=self._push_followups(hot, sorted(set(payload.actor_ids)))
                )
            return TaskResult(success=False, error=unavailable)
        assert translator is not None

        force = payload.force or payload.force_lang is not None
        ids = await self._repo.list_overview_translate_candidates(
            actor_ids=payload.actor_ids or None, include_done=force, include_manual=not force
        )
        result = ActorOverviewTranslateResult(requested=len(ids))
        changed: list[int] = []
        flawed: list[int] = []  # (fork) 排队尾再试的: 先用着但译后检查还有毛病的, 和答得不合格、没有可用译文的
        # (fork) 名字表建一次整轮共用; 几万个名字, 放到线程里建
        names = await self._repo.list_protected_names() if ids else ([], [], [])
        known = await asyncio.to_thread(KnownNames.of, names)
        # (fork) 同时处理几个演员: 一个一个来时翻译器的并发名额只用到 1 个; 上限取任务开始时的 llm.max_concurrency.
        slots = asyncio.Semaphore(max(1, hot.llm.max_concurrency))
        done = 0

        async def one(actor_id: int) -> None:
            nonlocal done
            async with slots:
                if await self._step(
                    actor_id,
                    result,
                    force=force,
                    force_lang=payload.force_lang,
                    known=known,
                    retried=payload.retried,
                    flawed=flawed,
                ):
                    changed.append(actor_id)
                    if actor_id not in flawed:
                        actor_overview_backoff.record(True)
                if actor_id in flawed:  # (fork, Q599) R-25: 连续不合格时重译任务隔 30-300 秒再出队
                    actor_overview_backoff.record(False)
                done += 1
                await self.report_progress(done, len(ids), f"actor {actor_id}")

        # (fork, Q597) 原文是罗马字的走英译模型: 日文 (主模型) 的简介与介绍全做完才开始, 一批只换一次模型. 混着提交时
        # 英文的占着本处理器的并发名额等换模型, 日文进不来, 两个模型来回换载. 翻译器按送去的文字 (名字换成占位符
        # 之后) 选模型, 这里同一依据: 英文正文里只夹着汉字名的, 按原文看不是罗马字, 送去的却是
        romanized: set[int] = set()
        for actor in await self._repo.get_actors(ids):
            if actor.id is None or (source := overview_source(actor)) is None:
                continue
            terms = await self._terms(actor.id, actor.name, source.text, known)
            if is_romanized(_guard(source.text, terms).text):
                romanized.add(actor.id)
        tagline_failed = False
        with collect_fallbacks() as fallbacks:  # (fork)
            for english in (False, True):
                await _all_or_cancel([one(actor_id) for actor_id in ids if (actor_id in romanized) is english])
                tagline_failed |= await self._taglines(
                    payload, english=english, force=force and not payload.keep_taglines
                )
        result.note = fallbacks.summary() or None
        changed.sort()
        logger.info(
            "actor overview translate done",
            requested=result.requested,
            translated=result.translated,
            skipped=result.skipped,
            failed=result.failed,
            unchanged=result.unchanged,
        )
        if result.failed:  # (fork, Q492) 部分失败的任务至少有一条 WARNING
            logger.warning("actor overview translate finished with failures", failures=result.failures)
        push_ids = sorted(set(payload.actor_ids) if payload.push_after else set(changed))
        followups = self._push_followups(hot, push_ids)
        if flawed and payload.retried < MAX_QUALITY_RETRIES:
            # 排队再试的是有毛病的简介: 一句话介绍不重译 (没译成的另有下面那条不 force 的)
            retry = ActorOverviewTranslatePayload(
                actor_ids=sorted(flawed), force=True, keep_taglines=True, retried=payload.retried + 1
            )
            followups.append(
                FollowupTask(
                    key=f"actor-overview-retry:{payload.retried + 1}:{min(flawed)}",
                    task_type=TaskType.ACTOR_OVERVIEW_TRANSLATE,
                    payload=retry.model_dump(mode="json"),
                    priority=RETRY_PRIORITY,
                )
            )
        if tagline_failed and payload.retried < MAX_QUALITY_RETRIES:  # 不 force: 只补没译成的
            again = ActorOverviewTranslatePayload(actor_ids=payload.actor_ids, retried=payload.retried + 1)
            followups.append(
                FollowupTask(
                    key=f"actor-tagline-retry:{payload.retried + 1}",
                    task_type=TaskType.ACTOR_OVERVIEW_TRANSLATE,
                    payload=again.model_dump(mode="json"),
                    priority=RETRY_PRIORITY,
                )
            )
        return TaskResult(success=True, result=result, followups=followups)

    async def _taglines(self, payload: ActorOverviewTranslatePayload, *, english: bool, force: bool) -> bool:
        """(fork) 一句话介绍: 按写法去重后翻译, 译文另存 (原文不动). ``english``: 这一遍做罗马字写法的还是其余的."""
        hot, translator = self._settings()
        target = hot.scraping.field_language.get(MetadataField.PLOT)
        if target is None or not isinstance(translator, OverviewTranslator):
            return False
        failed: list[str] = []
        # (fork) 写进备用型号调用记录的对象: 介绍按写法去重, 只点名一位时才知道是谁
        subject = f"演员 #{payload.actor_ids[0]} 一句话介绍" if len(payload.actor_ids) == 1 else "演员一句话介绍"
        texts = await self._repo.list_actor_taglines(payload.actor_ids or None)
        texts = [text for text in texts if is_romanized(text) is english]
        records = await self._repo.tagline_translations(texts)
        slots = asyncio.Semaphore(max(1, hot.llm.max_concurrency))

        async def one(text: str) -> None:
            old = records.get(text)
            if old is not None and is_translation_refusal(old.translated_text):
                old = None  # (fork) 写进去的拒答句: 当作没译过
            if old is not None and not force:
                exhausted = (
                    old.status is not OverviewTranslationStatus.FAILED or old.attempts >= MAX_QUALITY_RETRIES + 1
                )
                if exhausted:
                    return
            async with slots:
                record = await self._tagline(text, translator, target, use_cache=not force, subject=subject)
            if record is None:
                return
            if record.status is OverviewTranslationStatus.FAILED:
                failed.append(text)
            if record.status is OverviewTranslationStatus.FAILED and old is not None and old.translated_text:
                record.status, record.translated_text = OverviewTranslationStatus.OK, old.translated_text
            await self._repo.save_tagline_translation(record)

        await _all_or_cancel([one(text) for text in texts])
        return bool(failed)

    async def _tagline(
        self, text: str, translator: OverviewTranslator, target: Language, *, use_cache: bool, subject: str = ""
    ) -> ActorTaglineTranslation | None:
        record = ActorTaglineTranslation(
            source_hash=source_hash(text), source_text=text, status=OverviewTranslationStatus.OK, target_lang=target
        )
        if not needs_llm_translation(text, target):
            converted = chinese_variant(text, target)
            if converted == text:
                return None
            record.translated_text = converted
            return record
        if intro_tagline(text) is None:  # (fork) 只是一个名字的不是介绍: 送去翻译, 模型会编出一段履历
            record.status = OverviewTranslationStatus.SKIPPED
            return record
        record.attempts, record.model = 1, translator.model_name
        kind: TranslationFailureKind | None = None  # (fork) 超时等记实际原因
        with collect_failures() as recorder, answering_models() as backups, translating_for(subject):
            try:
                raw = await translator.translate_overview(text, target, use_cache=use_cache)
            except Exception as exc:
                logger.warning("actor tagline translation raised", error=str(exc))
                raw, kind = None, classify_exception(exc)[0]
        cleaned = chinese_variant(raw.strip(), target) if raw else ""
        if not cleaned or still_source_language(cleaned, "ja" if has_kana(text) else "en"):
            record.status = OverviewTranslationStatus.FAILED
            if not cleaned:
                kind = kind or (recorder.failures[-1].kind if recorder.failures else None)
            record.error_kind = str(kind or TranslationFailureKind.INVALID_OUTPUT)
            return record
        if backups:  # (fork) 记实际作答的型号
            record.model = backups[-1]
        record.translated_text = cleaned
        record.error_kind = issue_summary(check_translation(cleaned, text, target))
        return record

    async def _step(
        self,
        actor_id: int,
        result: ActorOverviewTranslateResult,
        *,
        force: bool,
        force_lang: str | None,
        known: KnownNames,
        retried: int,
        flawed: list[int],
    ) -> bool:
        """处理一个演员 (重取设置与翻译器: 任务跑得久, 期间可能改了模型或提示词), 返回显示值是否变了."""
        hot, translator = self._settings()
        if translator is None or not isinstance(translator, OverviewTranslator):
            result.failed += 1
            self._note(result, str(actor_id), "翻译器不可用")
            return False
        target = hot.scraping.field_language.get(MetadataField.PLOT)
        if target is None:
            result.unchanged += 1
            return False
        return await self._one(
            actor_id,
            translator,
            target,
            result,
            force=force,
            force_lang=force_lang,
            known=known,
            retried=retried,
            flawed=flawed,
        )

    @staticmethod
    def _push_followups(hot: HotSettings, actor_ids: list[int]) -> list[FollowupTask]:
        """显示值变了 (或刮削后继要求) 的演员推送到媒体服务器; 未配置或开关关闭时不入队."""
        if not actor_ids or not hot.media_server.enabled or not hot.actor_scraping.auto_push:
            return []
        return [
            FollowupTask(
                key="actor-push:overview-translate",
                task_type=TaskType.ACTOR_PUSH,
                payload=ActorPushPayload(actor_ids=actor_ids).model_dump(mode="json"),
                priority=-1,
            )
        ]

    async def _one(
        self,
        actor_id: int,
        translator: OverviewTranslator,
        target: Language,
        result: ActorOverviewTranslateResult,
        *,
        force: bool,
        force_lang: str | None,
        known: KnownNames,
        retried: int,
        flawed: list[int],
    ) -> bool:
        """处理一个演员, 返回显示值是否变了."""
        actor = await self._repo.get_actor(actor_id)
        source = overview_source(actor) if actor is not None else None
        if actor is None or source is None:
            result.unchanged += 1
            return False
        current_row = (await self._repo.live_overview_translations([actor])).get(actor_id)
        before = display_overview(actor, current_row)
        if current_row is not None and is_translation_refusal(current_row.translated_text):
            current_row = None  # (fork) 拒答句不当「保留原有的 OK 译文」
        lang = force_lang or source.lang
        record = ActorOverviewTranslation(
            actor_id=actor_id,
            source_hash=source_hash(source.text),
            status=OverviewTranslationStatus.SKIPPED,
            source_lang=lang,
            target_lang=target,
            translated_at=datetime.now(UTC),
            attempts=0,
        )
        terms: tuple[list[str], list[str], list[str]] = ([], [], [])
        if source.kind == "manual":
            # 用户手写并加锁的文字不翻译 (锁只防重刮覆盖原文, 不挡翻译; 手写的是例外), 记为 skipped 不再算待翻译.
            record.source_lang = source.lang
        elif rename_chain_only(source.text):  # (fork, Q330) 只有专名的改名记录: 照原文显示, 记 skipped 不再算待翻译
            record.source_lang = lang
        elif lang is None or lang == "zh" or _TARGET_LANG_CODE.get(target) == lang:
            self._finish_without_llm(record, source.text, lang, target)
            if lang == "zh" and target in _ZH_LOCALE:
                terms = await self._terms(actor_id, actor.name, source.text, known)
                with translating_for(actor.name):  # (fork)
                    await self._mend_japanese(record, source.text, translator, target, terms)
                if record.status is OverviewTranslationStatus.FAILED:  # (fork)
                    self._note(result, actor.name, str(record.error_kind))
        else:
            terms = await self._terms(actor_id, actor.name, source.text, known)
            with asking_from(retried):  # (fork) 排队再试的换问法
                await self._translate(
                    record,
                    source,
                    translator,
                    target,
                    lang,
                    force=force,
                    actor_name=actor.name,
                    result=result,
                    terms=terms,
                    own_names=[actor.name, *await self._repo.get_actor_aliases(actor_id)],
                )
            # (fork) 重试用尽读音还是被改写: 程序换回原文读音
            last = retried >= MAX_QUALITY_RETRIES
            if record.status is OverviewTranslationStatus.OK and record.translated_text:
                if last:
                    record.translated_text = (
                        restore_reading(record.translated_text, source.text) or record.translated_text
                    )
                issues = check_translation(record.translated_text, source.text, target, terms[0], bio=True)
                record.error_kind = issue_summary(issues)
                if issues:
                    flawed.append(actor_id)
                if (
                    retried
                    and current_row is not None
                    and current_row.status is OverviewTranslationStatus.OK
                    and current_row.translated_text
                ):
                    old = check_translation(
                        current_row.translated_text, source.text, target, terms[0], bio=True, stored=True
                    )
                    if severity(old) <= severity(issues):  # 取毛病最少的一次
                        if last and await self._restore_kept(actor_id, source.text, current_row, target, terms[0]):
                            result.translated += 1
                            return True
                        if old:
                            await self._repo.note_overview_translation_failure(
                                actor_id, source_hash=record.source_hash, error_kind=str(issue_summary(old))
                            )
                            if actor_id not in flawed:
                                flawed.append(actor_id)
                        elif current_row.error_kind in QUALITY_FAILURES:
                            await self._repo.mark_overview_retried(
                                actor_id, source_hash=record.source_hash, strategy=LATEST_STRATEGY
                            )
                        result.unchanged += 1
                        return False
        if (
            record.status is OverviewTranslationStatus.FAILED
            and record.error_kind not in QUALITY_FAILURES
            and current_row is not None
            and current_row.error_kind in QUALITY_FAILURES
        ):
            # (fork) 服务连不上之类这次没问成: 记录停在原来的「不合格」上, 新问法以后还能自动再试
            result.failed += 1
            return False
        if (
            record.status is OverviewTranslationStatus.FAILED
            and current_row is not None
            and current_row.status is OverviewTranslationStatus.OK
        ):
            # 重译改了人名、答的不是译文或服务没给出译文: 保留原有的 OK 译文 (旧译文可能是好的), 只在原记录上记一次失败尝试.
            # 旧的坏译文要强制重译成功才会更新.
            if retried or (current_row.error_kind or "").startswith(CHECK_PREFIX):
                flawed.append(actor_id)  # (fork) 旧译文本来就有毛病: 排队再试
            if retried >= MAX_QUALITY_RETRIES and await self._restore_kept(
                actor_id, source.text, current_row, target, terms[0]
            ):
                result.translated += 1
                return True
            noted = await self._repo.note_overview_translation_failure(
                actor_id,
                source_hash=record.source_hash,
                error_kind=str(record.error_kind),
                error_retry=record.error_retry,
            )
            result.failed += 1 if noted else 0
            result.unchanged += 0 if noted else 1
            return False
        saved = await self._repo.save_overview_translation(actor_id, expected_overview=source.text, record=record)
        if not saved:
            # 翻译期间简介被改动 (又一次刮削或用户编辑): 这次结果作废, 以最新的为准.
            result.unchanged += 1
            return False
        match record.status:
            case OverviewTranslationStatus.OK:
                result.translated += 1
            case OverviewTranslationStatus.FAILED:
                result.failed += 1
                if record.error_kind in QUALITY_FAILURES:  # (fork)
                    flawed.append(actor_id)
            case _:
                result.skipped += 1
        after = display_overview(actor, record)
        return after != before

    async def _restore_kept(
        self,
        actor_id: int,
        source: str,
        row: ActorOverviewTranslation,
        target: Language,
        required: Sequence[str],
    ) -> bool:
        """(fork) 留用的旧译文改写了读音: 换回原文读音存下. 没改写或认不出位置时返回 False, 照原来处理."""
        restored = restore_reading(row.translated_text or "", source)
        if restored is None:
            return False
        record = ActorOverviewTranslation(**row.model_dump())
        record.translated_text, record.attempts = restored, 0
        record.error_kind = issue_summary(check_translation(restored, source, target, required, bio=True))
        return await self._repo.save_overview_translation(actor_id, expected_overview=source, record=record)

    async def _mend_japanese(
        self,
        record: ActorOverviewTranslation,
        text: str,
        translator: OverviewTranslator,
        target: Language,
        terms: tuple[Sequence[str], Sequence[str], Sequence[str]],
    ) -> None:
        """(fork) 中文简介里整句没译的日文单独翻译后换回去 (原文不动, 换好的整篇存第二层).

        翻译抛错时只把这一位记为失败 (以后照常再试), 不往外抛: 抛出去会取消同批其它演员."""
        mended = record.translated_text or text
        model = translator.model_name  # (fork) 实际作答的型号: 有一句是备用译的就记备用
        for sentence in japanese_sentences(text):
            try:
                translated, answered = await self._mend_sentence(sentence, translator, target, terms)
                if answered:
                    model = answered
            except Exception as exc:
                logger.warning("actor overview mending raised", actor_id=record.actor_id, error=str(exc))
                kind, record.error_status_code = classify_exception(exc)
                record.status = OverviewTranslationStatus.FAILED
                record.translated_text, record.error_kind = None, str(kind)
                record.model, record.attempts = translator.model_name, 1
                return
            if translated:
                mended = mended.replace(chinese_variant(sentence, target), translated.strip()).replace(
                    sentence, translated.strip()
                )
        if mended != (record.translated_text or text):
            record.status = OverviewTranslationStatus.OK
            record.translated_text = mended
            record.model = model

    async def _mend_sentence(
        self,
        sentence: str,
        translator: OverviewTranslator,
        target: Language,
        terms: tuple[Sequence[str], Sequence[str], Sequence[str]],
    ) -> tuple[str | None, str | None]:
        """(fork) 单独翻译一整句日文, 专名保护同 ``_translate``. 返回 (译句, 被采用那次作答的备用型号; 主用答的为 ``None``);
        两次都没译成或没保住名字时译句为 ``None``: 这一句保留原文."""
        required, aliases, glossary = terms
        guarded = _guard(sentence, terms)
        roles = assign_roles(guarded.terms, (*required, *aliases))
        altered = False
        for attempt in (1, 2, 3):  # 第二次起跳过缓存: 第一次的坏译文已按相同键写进缓存
            # (fork) 第三次只在主用没保住名字时问备用型号, 请求与第一次相同
            backup = attempt == 3
            if backup and not (
                altered and isinstance(translator, LLMTranslator) and translator.can_ask_backup(guarded.text)
            ):
                break
            with (
                asking_backup() if backup else nullcontext(),
                playing(roles, 0 if backup else attempt - 1),
                answering_models() as backups,
            ):
                raw = await translator.translate_overview(
                    guarded.text, target, use_cache=attempt == 1, glossary=glossary
                )
            if not raw:
                break
            cleaned = chinese_variant(raw.strip(), target)
            if cleaned == guarded.text or still_source_language(cleaned, "ja"):  # 还没换回名字时判
                continue
            restored = guarded.restore(cleaned)
            if restored is not None and not guarded.missing(restored):
                return restored, backups[-1] if backups else None
            altered = True
            logger.info("actor overview mending altered names", attempt=attempt)
        return None, None

    @staticmethod
    def _finish_without_llm(record: ActorOverviewTranslation, text: str, lang: str | None, target: Language) -> None:
        """来源是中文 (含维基 zh 版里夹的假名) 只做简繁转换; 判不出来源语言或来源已是目标语言: 跳过."""
        if lang == "zh":
            converted = chinese_variant(text, target)
            if converted != text:
                record.status = OverviewTranslationStatus.OK
                record.translated_text = converted
                record.prompt_digest = _ZHCONV_DIGEST
        record.attempts = 0

    async def _translate(
        self,
        record: ActorOverviewTranslation,
        source: OverviewSource,
        translator: OverviewTranslator,
        target: Language,
        lang: str,
        *,
        force: bool,
        actor_name: str,
        result: ActorOverviewTranslateResult,
        terms: tuple[Sequence[str], Sequence[str], Sequence[str]] = ((), (), ()),
        own_names: Sequence[str] = (),  # (fork) 本人的名字与别名
    ) -> None:
        record.attempts = 1
        record.model = translator.model_name
        record.prompt_digest = translator.overview_prompt_digest(target, terms[2])
        error_kind: str | None = None
        status_code: int | None = None
        translated: str | None = None
        required, aliases, glossary = terms
        guarded = _guard(source.text, terms)
        roles = assign_roles(guarded.terms, (*required, *aliases))
        # (fork, Q480) 只有本人名字与事务所名带假名的原文 (经历串之类), 原样返回就是对的
        echo_ok = lang == "ja" and only_names_have_kana(source.text, own_names)
        with (
            collect_failures() as recorder,
            translating_for(actor_name),
            keeping_names(own_names),
        ):
            answered: str | None = None
            for attempt in (1, 2):
                # 第二次跳过缓存: 第一次的坏译文已按相同键写进缓存. 原因以最后一次为准.
                error_kind = None
                raw: str | None = None
                try:
                    # (fork) 人名换成替身再送模型, 见 ``llm/stand_in.py``; 备用作答按每次尝试分开记
                    with answering_models() as backups, playing(roles, attempt - 1):
                        raw = await translator.translate_overview(
                            guarded.text, target, use_cache=not force and attempt == 1, glossary=glossary
                        )
                except Exception as exc:
                    logger.warning("actor overview translation raised", actor=actor_name, error=str(exc))
                    kind, status_code = classify_exception(exc)
                    error_kind = str(kind)
                if not raw:
                    break
                cleaned = chinese_variant(raw.strip(), target) if target in _ZH_LOCALE else raw.strip()
                kept = echo_ok and raw.strip() == guarded.text.strip()  # (fork, Q480) 原样返回且这样就是对的
                if not kept and (cleaned == guarded.text or still_source_language(cleaned, lang)):
                    error_kind = str(TranslationFailureKind.INVALID_OUTPUT)
                    continue
                restored = guarded.restore(cleaned)
                if restored is not None and not guarded.missing(restored):
                    translated, error_kind = restored, None
                    answered = backups[-1] if backups else None
                    break
                error_kind = str(TranslationFailureKind.NAMES_ALTERED)
                logger.info("actor overview translation altered names", actor=actor_name, attempt=attempt)
            # (fork) 主用两次都没保住名字: 备用型号再译一次 (请求与第一次逐字相同)
            if (
                not translated
                and error_kind == str(TranslationFailureKind.NAMES_ALTERED)
                and isinstance(translator, LLMTranslator)
                and translator.can_ask_backup(guarded.text)
            ):
                logger.info("actor overview altered names, asking backup model", actor=actor_name)
                try:
                    with asking_backup(), answering_models() as backups, playing(roles, 0):
                        raw = await translator.translate_overview(
                            guarded.text, target, use_cache=False, glossary=glossary
                        )
                except Exception as exc:
                    logger.warning("actor overview translation raised", actor=actor_name, error=str(exc))
                    raw = None
                if raw:
                    cleaned = chinese_variant(raw.strip(), target) if target in _ZH_LOCALE else raw.strip()
                    restored = guarded.restore(cleaned)
                    if (
                        cleaned != guarded.text
                        and not still_source_language(cleaned, lang)
                        and restored is not None
                        and not guarded.missing(restored)
                    ):
                        translated, error_kind = restored, None
                        answered = backups[-1] if backups else None
        if answered:  # (fork) 记被采用那次实际作答的型号
            record.model = answered
        if translated:
            if unromanized := unromanized_glossary(translated, glossary):
                logger.warning(
                    "overview translation may have transliterated studio names", actor=actor_name, names=unromanized
                )
            record.status = OverviewTranslationStatus.OK
            record.translated_text = translated
            return
        event = recorder.failures[-1] if recorder.failures else None
        if error_kind is None:
            error_kind = str(event.kind if event else TranslationFailureKind.OTHER)
            status_code = event.status_code if event else None
        record.status = OverviewTranslationStatus.FAILED
        record.error_kind = error_kind
        record.error_status_code = status_code
        # (fork) 不合格的失败记下走到过的最新问法: 之后程序加了新问法才自动再试 (``scheduler/auto_retranslate.py``)
        record.error_retry = LATEST_STRATEGY if error_kind in QUALITY_FAILURES else (event.retry if event else None)
        self._note(result, actor_name, error_kind)

    async def _terms(
        self, actor_id: int, name: str, text: str, known: KnownNames
    ) -> tuple[list[str], list[str], list[str]]:
        """原样保留的名字 ``(必需, 可省略, 片商系列参考表)``, 口径见 ``translate_terms.actor_terms``."""
        return actor_terms(name, await self._repo.get_actor_aliases(actor_id), text, known)

    @staticmethod
    def _note(result: ActorOverviewTranslateResult, name: str, reason: str) -> None:
        if len(result.failures) < _FAILURES_LIMIT:
            result.failures.append(f"{name}: {reason}")


def _guard(text: str, terms: tuple[Sequence[str], Sequence[str], Sequence[str]]) -> GuardedText:
    """(fork) 送翻译的写法: ``terms`` 里的名字换成占位符."""
    required, aliases, _ = terms
    return protect(text, required, aliases, droppable=opening_readings(text))


async def _all_or_cancel(jobs: Sequence[Coroutine[Any, Any, None]]) -> None:
    """(fork) 并发跑完全部; 任何一个抛出 (含任务被取消) 时取消其余的并等它们结束, 再把原异常抛出, 不留后台残留."""
    tasks = [asyncio.create_task(job) for job in jobs]
    try:
        await asyncio.gather(*tasks)
    finally:
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
