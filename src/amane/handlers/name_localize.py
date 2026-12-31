"""NAME_LOCALIZE (fork): 生成名称中文版, 只写 ``localized_names`` 与第二层留痕, 不改任何原名.

两段: 先按规则 (手动 / 公认 / 字形) 定能定的, 一次写库; 带 ``machine`` 时再把剩下的逐个送本机大模型, 每 20 个写一次库,
到了时限 (``max_minutes`` 或设置 ``name_zh.machine_minutes``) 就停, 剩下的留到下一次. 排队见 ``localized_names/auto.py``.
走影片翻译同一个翻译器实例 (并发上限、限速与缓存都是它的); 任务类型另受 ``worker.type_concurrency`` 限制为 1.
"""

from __future__ import annotations

import asyncio
import hashlib
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Protocol, runtime_checkable

import structlog

from ..db.localized_name_models import LocalizedName, LocalizedNameStatus, NameOrigin
from ..enums import Language, MetadataField, NameKind
from ..llm.failures import classify_exception, collect_failures
from ..llm.fallback import collect_fallbacks  # (fork)
from ..llm.translator import answering_models, translating_for  # (fork)
from ..localized_names.generate import check_machine_output, decide, recognized_for_actor
from ..localized_names.records import record_changes, record_removed
from ..localized_names.rules import to_variant
from ..localized_names.sources import MdcxMapping, load_mdcx, wiki_labels
from .models import NameLocalizeKindCounts, NameLocalizePayload, NameLocalizeResult
from .protocol import TaskHandler, TaskResult

if TYPE_CHECKING:
    from ..config import HotSettings, NameZhConfig
    from ..db.repository import Repository
    from ..llm import Translator
    from ..net.http import WebClient
    from .hot_source import HotSource

logger = structlog.get_logger()

__all__ = ["NAME_LOCALIZE_PRIORITY", "NameLocalizeHandler", "enabled_kinds"]

NAME_LOCALIZE_PRIORITY = -2
"""低于刮削、推送与一般任务, 不挤占它们."""

_KIND_ORDER = (NameKind.ACTOR, NameKind.SERIES, NameKind.PUBLISHER, NameKind.STUDIO, NameKind.TITLE)
_NAME_FIELD = {
    NameKind.ACTOR: MetadataField.ACTORS,
    NameKind.SERIES: MetadataField.SERIES,
    NameKind.STUDIO: MetadataField.STUDIO,
    NameKind.PUBLISHER: MetadataField.PUBLISHER,
}
_SAVE_EVERY = 20
_FAILURES_LIMIT = 50
_MAX_ATTEMPTS = 3
"""机翻连续失败这么多次后不再自动重试 (手动「重新生成」不受限)."""


@runtime_checkable
class NameTranslator(Protocol):
    @property
    def model_name(self) -> str: ...

    def name_prompt(self, target: Language, field: MetadataField) -> str: ...

    async def translate_name(
        self, text: str, target: Language, field: MetadataField, *, use_cache: bool = True
    ) -> str | None: ...

    async def translate(
        self, text: str, target: Language, field: MetadataField, *, use_cache: bool = True, glossary: Sequence[str] = ()
    ) -> str | None: ...


def enabled_kinds(cfg: NameZhConfig) -> list[NameKind]:
    return [k for k in _KIND_ORDER if k is not NameKind.TITLE or cfg.translate_title]


def _skip_failed(existing: LocalizedName | None, payload: NameLocalizePayload) -> bool:
    """上次机翻失败的: 不重试失败时跳过; 连续失败满次数后只有点名重新生成才再试."""
    if existing is None or existing.status is not LocalizedNameStatus.FAILED:
        return False
    return not payload.retry_failed or (existing.attempts >= _MAX_ATTEMPTS and not payload.names)


def _machine_allowed(cfg: NameZhConfig, kind: NameKind) -> bool:
    return cfg.translate_title if kind is NameKind.TITLE else kind in cfg.machine_kinds


class NameLocalizeHandler(TaskHandler[NameLocalizePayload, NameLocalizeResult]):
    def __init__(
        self,
        repo: Repository,
        hot: HotSettings,
        translator: Translator | None,
        web_client: WebClient | None,
        *,
        data_dir: Path | None,
        hot_source: HotSource | None = None,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        super().__init__(payload_t=NameLocalizePayload, result_t=NameLocalizeResult)
        self._clock = clock
        self._repo = repo
        self._hot = hot
        self._translator = translator
        self._web_client = web_client
        self._data_dir = data_dir
        self._hot_source = hot_source

    def _settings(self) -> tuple[HotSettings, Translator | None, WebClient | None]:
        if self._hot_source is not None:
            return self._hot_source.hot(), self._hot_source.translator(), self._hot_source.web_client()
        return self._hot, self._translator, self._web_client

    async def handle(self, payload: NameLocalizePayload) -> TaskResult[NameLocalizeResult]:
        hot, translator, client = self._settings()
        cfg = hot.name_zh
        result = NameLocalizeResult()
        if not cfg.enabled:
            result.note = "名称中文版没有启用 (name_zh.enabled)"
            return TaskResult(success=True, result=result)
        target = cfg.target
        kinds = [k for k in enabled_kinds(cfg) if not payload.kinds or k in payload.kinds]
        mdcx: MdcxMapping | None = None
        if NameKind.ACTOR in kinds and self._data_dir is not None:
            mdcx = await load_mdcx(self._data_dir, client, cfg.mdcx_actor_url, target)
            if mdcx is None:
                result.note = "MDCx 演员对照表下载失败且本地没有, 本次公认中文名只有维基一个来源"
        pending: dict[NameKind, list[tuple[str, LocalizedName | None]]] = {}
        for kind in kinds:
            counts = result.kinds.setdefault(kind, NameLocalizeKindCounts())
            pending[kind] = await self._rules(kind, cfg, target, payload, mdcx, counts, result)
        if not payload.machine:
            for kind, items in pending.items():
                result.kinds[kind].pending_machine = len(items)
            return TaskResult(success=True, result=result)
        if not isinstance(translator, NameTranslator):
            for kind, items in pending.items():
                result.kinds[kind].pending_machine = len(items)
            result.note = "翻译器不可用: 大模型翻译未启用, 或当前翻译器不支持名称翻译"
            return TaskResult(success=True, result=result)
        deadline = self._clock() + 60 * (payload.max_minutes or cfg.machine_minutes)
        progress = _Progress(total=sum(len(items) for items in pending.values()))
        with collect_fallbacks() as fallbacks:  # (fork)
            for kind, items in pending.items():
                queue = [item for item in items if not _skip_failed(item[1], payload)]
                processed = await self._machine_kind(
                    kind, queue, translator, target, deadline, max(1, hot.llm.max_concurrency), result, progress
                )
                if processed < len(queue):
                    result.stopped_early = True
                    result.kinds[kind].pending_machine += len(queue) - processed
                    for later in list(pending)[list(pending).index(kind) + 1 :]:
                        result.kinds[later].pending_machine += len(pending[later])
                    break
        if fallbacks.switched:  # (fork)
            result.note = "; ".join(part for part in (result.note, fallbacks.summary()) if part)
        logger.info("name localize done", kinds={k: v.model_dump() for k, v in result.kinds.items()})
        return TaskResult(success=True, result=result)

    async def _rules(
        self,
        kind: NameKind,
        cfg: NameZhConfig,
        target: Language,
        payload: NameLocalizePayload,
        mdcx: MdcxMapping | None,
        counts: NameLocalizeKindCounts,
        result: NameLocalizeResult,
    ) -> list[tuple[str, LocalizedName | None]]:
        """规则能定的写库, 返回还要机翻的 ``(原名, 现有行)``."""
        names = list(
            dict.fromkeys(n.strip() for n in payload.names if n.strip())
        ) or await self._repo.names_to_localize(kind)
        counts.names = len(names)
        existing = await self._repo.localized_names(kind, target, names if payload.names else None)
        manual_elsewhere = {
            row.source_text: row
            for row in await self._repo.manual_localized_names(kind)
            if row.target != target and row.value
        }
        evidence = await self._repo.actor_name_evidence(names) if kind is NameKind.ACTOR else {}
        drafts: list[LocalizedName] = []
        need: list[tuple[str, LocalizedName | None]] = []
        stale: list[str] = []
        allowed = _machine_allowed(cfg, kind)
        for name in names:
            row = existing.get(name)
            if row is None and name in manual_elsewhere:
                drafts.append(_converted_manual(manual_elsewhere[name], target))
                continue
            recognized = None
            if kind is NameKind.ACTOR:
                info = evidence.get(name)
                recognized = recognized_for_actor(
                    name,
                    target,
                    mdcx=mdcx.by_jp if mdcx is not None else None,
                    wiki=wiki_labels(info.raw, name, target) if info is not None else [],
                    min_sources=cfg.min_sources,
                )
            decision = decide(kind, name, target, existing=row, recognized=recognized, machine_allowed=allowed)
            if decision.draft is not None:
                if mdcx is not None and recognized is not None:
                    decision.draft.evidence["mdcx_file"] = mdcx.sha256
                if row is not None:
                    decision.draft.attempts = row.attempts if row.origin is decision.draft.origin else 0
                drafts.append(decision.draft)
            else:
                if decision.drop:
                    stale.append(name)
                if decision.needs_machine:
                    need.append((name, None if decision.drop else row))
        counts.changed += await self._save(drafts, source="rules")
        for name in stale:
            removed = await self._repo.delete_localized_name(
                kind, name, str(target), record=False, up_to=NameOrigin.RULE
            )
            if removed is not None:
                await record_removed(removed, source="rules", decided_by="system")
                counts.changed += 1
        return need

    async def _machine_kind(
        self,
        kind: NameKind,
        queue: list[tuple[str, LocalizedName | None]],
        translator: NameTranslator,
        target: Language,
        deadline: float,
        concurrency: int,
        result: NameLocalizeResult,
        progress: _Progress,
    ) -> int:
        """一个种类的机翻: ``concurrency`` 路同时请求 (跟随 ``llm.max_concurrency``, 翻译器内部另有并发与限速闸),
        每路取下一条前看时限. 返回翻完的条数 (少于 ``len(queue)`` 即到了时限)."""
        counts = result.kinds[kind]
        pending = iter(queue)
        batch: list[LocalizedName] = []
        processed = 0

        async def flush() -> None:
            drafts = batch[:]
            batch.clear()
            counts.changed += await self._save(drafts, source="machine")

        async def worker() -> None:
            nonlocal processed
            while self._clock() < deadline:
                item = next(pending, None)
                if item is None:
                    return
                text, existing = item
                draft = await self._machine(kind, text, existing, translator, target)
                processed += 1
                if draft.status is LocalizedNameStatus.OK:
                    counts.machine_ok += 1
                else:
                    counts.machine_failed += 1
                    if len(result.failures) < _FAILURES_LIMIT:
                        result.failures.append(f"{text}: {draft.evidence.get('error')}")
                batch.append(draft)
                if len(batch) >= _SAVE_EVERY:
                    await flush()
                progress.done += 1
                await self.report_progress(progress.done, progress.total, f"{kind}: {text[:30]}")

        await asyncio.gather(*(worker() for _ in range(min(concurrency, len(queue)))))
        await flush()
        return processed

    async def _machine(
        self, kind: NameKind, text: str, existing: LocalizedName | None, translator: NameTranslator, target: Language
    ) -> LocalizedName:
        attempts = (existing.attempts if existing is not None and existing.origin is NameOrigin.MACHINE else 0) + 1
        field = MetadataField.TITLE if kind is NameKind.TITLE else _NAME_FIELD[kind]
        output: str | None = None
        error: str | None = None
        kind_seen: str | None = None  # (fork) 翻译器记下的失败类别: 没拿到译文时用它当原因, 不记成「empty」
        model = ""  # (fork) 备用型号作答时它的型号名
        with translating_for(text[:40]):  # (fork) 两次尝试算一轮
            for attempt in (1, 2):
                # 第二次跳过缓存: 第一次的坏译文已按相同键写进缓存.
                try:
                    with collect_failures() as recorder, answering_models() as backups:
                        if kind is NameKind.TITLE:
                            output = await translator.translate(text, target, field, use_cache=attempt == 1)
                        else:
                            output = await translator.translate_name(text, target, field, use_cache=attempt == 1)
                except Exception as exc:
                    logger.warning("name translation raised", kind=kind, text=text, error=str(exc))
                    output, error = None, str(classify_exception(exc)[0])
                    break
                model = backups[-1] if backups else ""  # (fork)
                value, error = check_machine_output(kind, text, output, target)
                if recorder.failures:
                    kind_seen = str(recorder.failures[-1].kind)
                if error == "empty" and kind_seen:
                    error = kind_seen
                if value is not None:
                    return LocalizedName(
                        kind=kind,
                        source_key="",
                        source_text=text,
                        target=target,
                        value=value,
                        origin=NameOrigin.MACHINE,
                        status=LocalizedNameStatus.OK,
                        evidence={
                            "model": model or translator.model_name,  # (fork)
                            "prompt": _digest(translator.name_prompt(target, field)),
                        },
                        attempts=attempts,
                    )
        return LocalizedName(
            kind=kind,
            source_key="",
            source_text=text,
            target=target,
            value=None,
            origin=NameOrigin.MACHINE,
            status=LocalizedNameStatus.FAILED,
            evidence={
                "model": model or translator.model_name,  # (fork)
                "error": error or "empty",
                "output": (output or "")[:200],
            },
            attempts=attempts,
        )

    async def _save(self, drafts: list[LocalizedName], *, source: str) -> int:
        if not drafts:
            return 0
        changed = await self._repo.save_localized_names(drafts)
        await record_changes(changed, source=source)
        return len(changed)


@dataclass(slots=True)
class _Progress:
    total: int
    done: int = 0


def _digest(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()[:12]


def _converted_manual(row: LocalizedName, target: Language) -> LocalizedName:
    """换了简繁: 另一个变体下的手动中文版转写过来, 仍算手动."""
    return LocalizedName(
        kind=row.kind,
        source_key="",
        source_text=row.source_text,
        target=target,
        value=to_variant(row.value or "", target),
        origin=NameOrigin.MANUAL,
        status=LocalizedNameStatus.OK,
        evidence={"converted_from": row.target},
    )
