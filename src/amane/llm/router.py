"""(fork) 问模型入口: 按任务取「方式 + 主用型号 + 备用型号」, 主用拒答或出错时用同样的提示词问备用一次.

裁决、打码还原、待审建议、分类查重、标签类别、系列种类都经这里发请求:

- ``ModelRouter`` 按 ``nfo_import`` 与 ``task_models`` 给每项任务拼出一条 ``TaskRoute``; 本机 CLI 客户端、型号列表、
  见过的型号、刚确认不可用的型号在同一个 ``ModelRouter`` 里共用.
- ``TaskRoute.ask`` 问一次 (需要时再问备用), 结果是 ``Routed``; ``TaskRoute.log`` 记任务结果里的计数与 ``llm_calls``.

什么情况换备用、备用用哪个型号的判定在 ``fallback.py``.
"""

from collections.abc import Awaitable, Callable
from contextvars import ContextVar
from dataclasses import dataclass
from typing import Protocol

import structlog
from aiolimiter import AsyncLimiter
from httpx2 import AsyncClient
from pydantic_ai.direct import model_request
from pydantic_ai.messages import ModelMessage, ModelRequest, SystemPromptPart, UserPromptPart
from pydantic_ai.models import Model

from .. import failures
from ..config import NfoImportConfig, NfoLlmProvider
from ..config.manager import LlmTask, TaskModel
from ..enums import ApiType, MetadataField
from ..observability import get_task_id
from ..utils.claude_models import alias_line, previous_line
from . import offline
from .claude_cli import ClaudeCliClient, build_cli_client
from .failures import TranslationFailureKind, classify_exception, record_failure  # (fork)
from .fallback import (
    AnswerCheck,
    Attempt,
    BackupPlan,
    Failure,
    FailureCause,
    FallbackEvent,
    ModelSightings,
    UnavailableModels,
    ask_with_backup,
    attempt_from_cli,
    attempt_from_response,
    classify_error,
    concrete_model,
    is_local_service,
    plan_backup,
    record_call,
)
from .latest_model import ModelCatalog, PreviousClaudeModel
from .model import build_model
from .rulings import CallSignature, RulingStore, redact_url
from .shared_slots import PaceKey
from .transport import llm_http_client

logger = structlog.get_logger()

CLI_SWITCHED = "过载或型号不可用（Claude Code 自己换的）"
NO_API_KEY = "没有接口密钥"
_SUBJECT_LIMIT = 200


@dataclass(frozen=True)
class TaskSettings:
    """一项任务实际用的方式与型号 (覆盖项合到统一设置上之后)."""

    provider: NfoLlmProvider
    model: str
    fallback_model: str


def task_settings(config: NfoImportConfig, task: LlmTask) -> TaskSettings:
    override = config.task_models.get(task, TaskModel())
    return TaskSettings(
        provider=override.provider or config.provider,
        model=override.model or config.model,
        fallback_model=config.fallback_model if override.fallback_model is None else override.fallback_model,
    )


def with_unmask_fallback(config: NfoImportConfig, fallback: str) -> NfoImportConfig:
    """(fork) 打码还原的备用型号取 ``unmask.fallback_model``; 任务表里单独设过的照表里的.

    走接口而主用不是 Claude 型号 (别家或本机模型) 时, 那个接口问不了 Claude, 不套用.
    """
    override = config.task_models.get(LlmTask.UNMASK, TaskModel())
    if override.fallback_model is not None:
        return config
    settings = task_settings(config, LlmTask.UNMASK)
    other_api = settings.provider is NfoLlmProvider.API and config.api_type is not ApiType.ANTHROPIC
    if other_api and "claude" not in settings.model:
        return config
    override = override.model_copy(update={"fallback_model": fallback})
    return config.model_copy(update={"task_models": {**config.task_models, LlmTask.UNMASK: override}})


def usable(config: NfoImportConfig, task: LlmTask) -> bool:
    """总开关开着, 且这项任务走本机 CLI, 或走接口而有密钥."""
    if not config.llm_enabled:
        return False
    return task_settings(config, task).provider is NfoLlmProvider.CLAUDE_CLI or bool(config.api_key)


def uses_cli(config: NfoImportConfig) -> bool:
    """有任务走本机 CLI."""
    return config.llm_enabled and any(
        task_settings(config, task).provider is NfoLlmProvider.CLAUDE_CLI for task in LlmTask
    )


def call_identity(config: NfoImportConfig, provider: NfoLlmProvider, model: str) -> CallSignature:
    """调用身份: 方式与模型名; 接口方式另带地址 (落库的去掉凭据, 原值只以摘要进键)."""
    if provider is NfoLlmProvider.CLAUDE_CLI:
        return CallSignature(model=f"claude_cli/{model or 'default'}")
    base_url = config.base_url or ""
    return CallSignature(
        model=f"{config.api_type}/{model}", params={"base_url": redact_url(base_url)}, key_extra=base_url
    )


# ── 一个型号 ──────────────────────────────────────────────────────────────────


@dataclass(frozen=True)
class Reply:
    attempt: Attempt
    error: Exception | None = None
    """接口请求抛出的异常 (处理器按它记任务问题)."""
    by_cli: bool = False
    """答复来自 ``--fallback-model`` 给的型号."""


class Side(Protocol):
    name: str
    """设置里的写法."""
    signature: CallSignature | None

    async def ask(self, label: str, system: str, user: str, check: AnswerCheck | None) -> Reply: ...


class HttpSide:
    def __init__(
        self,
        model: Model,
        limiter: AsyncLimiter,
        *,
        stage: PaceKey,
        name: str = "",
        signature: CallSignature | None = None,
        local_service: bool = False,
        sightings: ModelSightings | None = None,
    ) -> None:
        self.name = name or model.model_name
        self.signature = signature
        self._model = model
        self._limiter = limiter
        self._stage: PaceKey = stage
        self._local_service = local_service
        self._sightings = sightings

    async def ask(self, label: str, system: str, user: str, check: AnswerCheck | None) -> Reply:
        messages: list[ModelMessage] = [
            ModelRequest(parts=[SystemPromptPart(content=system), UserPromptPart(content=user)])
        ]
        offline.check(self._stage)
        async with (
            offline.shared_slot("llm", self._stage, self._limiter.time_period),
            self._limiter,
        ):  # (fork) shared_slot: 重算子进程共用名额与发起间隔
            try:
                response = await model_request(self._model, messages)
            except Exception as e:
                logger.warning("llm request failed", stage=self._stage, label=label, error=str(e))
                return Reply(Attempt(failure=classify_error(e, local_service=self._local_service)), error=e)
        attempt = attempt_from_response(response, check)
        if self._sightings is not None:
            self._sightings.note(self.name, attempt.model)
        return Reply(attempt)


_no_cli_fallback: ContextVar[bool] = ContextVar("llm_no_cli_fallback", default=False)
"""(fork) 这次请求不给 Claude Code ``--fallback-model`` (拒答时不能让它自己换型号)."""


class CliSide:
    def __init__(
        self,
        client: ClaudeCliClient,
        *,
        stage: str,
        name: str = "",
        signature: CallSignature | None = None,
        model_arg: str | None = None,
        args: Callable[[], Awaitable[tuple[str, str | None]]] | None = None,
        sightings: ModelSightings | None = None,
    ) -> None:
        """``model_arg`` 为 None 时用客户端自己的型号. ``args``: 问之前现取 (``--model``, ``--fallback-model``)."""
        self.name = name
        self.signature = signature
        self._client = client
        self._stage = stage
        self._model_arg = model_arg
        self._args = args
        self._sightings = sightings

    async def ask(self, label: str, system: str, user: str, check: AnswerCheck | None) -> Reply:
        model, fallback_model = self._model_arg, None
        if self._args is not None:
            model, fallback_model = await self._args()
        if _no_cli_fallback.get():
            fallback_model = None
        kwargs: dict[str, str] = {}
        if model is not None:
            kwargs["model"] = model
        if fallback_model is not None:
            kwargs["fallback_model"] = fallback_model
        offline.check(self._stage)
        answer = await self._client.ask_answer(label, system, user, **kwargs)
        attempt = attempt_from_cli(answer.text, answer.model, answer.failure, check)
        refused = attempt.failure is not None and attempt.failure.cause is FailureCause.REFUSAL
        if answer.stop_reason == "max_tokens" and answer.text is not None and not refused:
            attempt = Attempt(attempt.text, attempt.model, Failure.of(FailureCause.TRUNCATED))
        if self._sightings is not None:
            self._sightings.note(self.name, attempt.model, via_fallback=answer.by_cli_fallback)
        return Reply(attempt, by_cli=answer.by_cli_fallback)


class UnusableSide:
    """这项任务走接口而没有密钥: 不发请求."""

    signature: CallSignature | None = None

    def __init__(self, name: str) -> None:
        self.name = name

    async def ask(self, label: str, system: str, user: str, check: AnswerCheck | None) -> Reply:
        return Reply(Attempt(failure=Failure.of(FailureCause.AUTH, NO_API_KEY)))


# ── 一项任务 ──────────────────────────────────────────────────────────────────


@dataclass(frozen=True)
class Routed:
    """问一次 (含备用) 的结果."""

    primary: Attempt
    primary_name: str
    backup: Attempt | None = None
    backup_name: str = ""
    signature: CallSignature | None = None
    """实际作答那一方的调用身份."""
    error: Exception | None = None
    """最后那次请求抛出的异常."""
    by_cli: bool = False

    @property
    def answer(self) -> Attempt:
        return self.backup if self.backup is not None else self.primary

    def event(self, task: str, subject: str, ruling_id: int | None = None) -> FallbackEvent:
        return FallbackEvent(
            task=task,
            subject=subject[:_SUBJECT_LIMIT],
            primary=self.primary_name,
            primary_model=self.primary.model,
            failure=self.primary.failure,
            backup=self.backup_name if self.backup is not None else "",
            backup_model=self.backup.model if self.backup is not None else None,
            backup_failure=self.backup.failure if self.backup is not None else None,
            ruling_id=ruling_id,
            by_cli=self.by_cli,
        )


_CAUSE_FAILURES: dict[FailureCause, tuple[TranslationFailureKind, int | None]] = {
    FailureCause.TIMEOUT: (TranslationFailureKind.TIMEOUT, None),
    FailureCause.UNREACHABLE: (TranslationFailureKind.UNREACHABLE, None),
    FailureCause.CLI_UNAVAILABLE: (TranslationFailureKind.UNREACHABLE, None),
    FailureCause.OVERLOADED: (TranslationFailureKind.HTTP_ERROR, 503),
    FailureCause.SERVER_ERROR: (TranslationFailureKind.HTTP_ERROR, 500),
    FailureCause.RATE_LIMITED: (TranslationFailureKind.HTTP_ERROR, 429),
}


def record_routed_failure(field: MetadataField, routed: Routed) -> None:
    """(fork) 没拿到正文时记一条失败; 连不上、过载、限流的任务结束后自动再试. Claude Code 不抛异常, 按失败原因记."""
    if routed.error is not None:
        record_failure(field, *classify_exception(routed.error))
        return
    failure = routed.answer.failure
    if routed.answer.text is None and failure is not None:
        record_failure(field, *_CAUSE_FAILURES.get(failure.cause, (TranslationFailureKind.OTHER, None)))


@dataclass(frozen=True)
class Backup:
    """备用那一方: ``lookup`` 只用来找留存 (不联网), ``side`` 在要问时现取."""

    plan: BackupPlan
    lookup: CallSignature | None
    side: Callable[[], Awaitable[Side | None]]


async def _no_backup() -> Backup | None:
    return None


class TaskRoute:
    def __init__(
        self,
        task: LlmTask,
        primary: Side,
        *,
        backup: Callable[[], Awaitable[Backup | None]] = _no_backup,
        unavailable: UnavailableModels | None = None,
        skip_minutes: int = 0,
        store: RulingStore | None = None,
        http_client: AsyncClient | None = None,
    ) -> None:
        self.task = task
        self.primary = primary
        self._backup = backup
        self._unavailable = unavailable or UnavailableModels()
        self._skip_minutes = skip_minutes
        self._store = store
        self._http_client = http_client

    async def aclose(self) -> None:
        if self._http_client is not None:
            await self._http_client.aclose()

    async def lookup_signatures(self) -> CallSignature | None:
        """备用的调用身份 (找留存用); 没有备用或认不出具体型号时为 None."""
        backup = await self._backup()
        return backup.lookup if backup is not None else None

    def _key(self) -> str:
        signature = self.primary.signature
        if signature is None:
            return self.primary.name
        return f"{signature.model}\x00{signature.key_extra}"

    async def ask(
        self,
        label: str,
        system: str,
        user: str,
        check: AnswerCheck | None = None,
        *,
        switch: Callable[[FailureCause], bool] | None = None,
        cli_fallback: bool = True,
    ) -> Routed:
        """问主用; 该换时把同一份 ``system`` / ``user`` 交给备用. ``switch`` 进一步限定哪些原因才换.
        ``cli_fallback=False`` (fork): 主用不带 ``--fallback-model``."""
        backup = await self._backup()
        side = await backup.side() if backup is not None else None
        first = Reply(Attempt())
        second = Reply(Attempt())

        async def ask_primary(s: str, u: str) -> Attempt:
            nonlocal first
            token = _no_cli_fallback.set(not cli_fallback)
            try:
                first = await self.primary.ask(label, s, u, check)
            finally:
                _no_cli_fallback.reset(token)
            failure = first.attempt.failure
            if failure is not None:
                self._unavailable.mark(self._key(), failure, self._skip_minutes)
            return first.attempt

        async def ask_backup(s: str, u: str) -> Attempt:
            nonlocal second
            assert side is not None
            second = await side.ask(label, s, u, check)
            return second.attempt

        outcome = await ask_with_backup(
            system,
            user,
            primary=ask_primary,
            backup=ask_backup if side is not None else None,
            skip=self._unavailable.failure(self._key()) if side is not None else None,
            # Claude Code 自己换过备用的, 不再问一次.
            switch=lambda cause: not first.by_cli and (switch is None or switch(cause)),
        )
        if first.by_cli and side is not None:
            return Routed(
                primary=Attempt(failure=Failure.of(FailureCause.OVERLOADED, CLI_SWITCHED)),
                primary_name=self.primary.name,
                backup=first.attempt,
                backup_name=side.name,
                signature=side.signature,
                error=first.error,
                by_cli=True,
            )
        asked_backup = outcome.backup is not None and side is not None
        return Routed(
            primary=outcome.primary,
            primary_name=self.primary.name,
            backup=outcome.backup,
            backup_name=side.name if asked_backup and side is not None else "",
            signature=side.signature if asked_backup and side is not None else self.primary.signature,
            error=second.error if asked_backup else first.error,
        )

    async def log(self, routed: Routed, subject: str, *, ruling_id: int | None = None, always: bool = False) -> None:
        """记任务结果里的计数; 走了备用的 (``always`` 时每次) 另在 ``llm_calls`` 记一行."""
        event = routed.event(str(self.task), subject, ruling_id)
        record_call(event)
        if self._store is None or not (always or event.switched):
            return
        try:
            with failures.watch("llm_call_log", "型号记录没写下"):
                await self._store.log_call(event, get_task_id())
        except Exception:
            logger.warning("llm call log failed", task=str(self.task), exc_info=True)


# ── 按设置拼出各任务 ──────────────────────────────────────────────────────────


class ModelRouter:
    """一次运行时装配里共用的状态: 本机 CLI 客户端 (额度冷却与并发上限)、型号列表、见过的型号."""

    def __init__(self, *, store: RulingStore | None = None, cli_client: ClaudeCliClient | None = None) -> None:
        self.store = store
        self.cli_client = cli_client
        self.catalog = ModelCatalog()
        self.sightings = ModelSightings()
        self.unavailable = UnavailableModels()
        self._seeded = False
        self._reported_no_previous: set[str] = set()

    def client(self, config: NfoImportConfig) -> ClaudeCliClient:
        if self.cli_client is None:
            self.cli_client = build_cli_client(config)
        return self.cli_client

    async def _seed(self) -> None:
        if self._seeded or self.store is None:
            return
        self._seeded = True
        try:
            for model in await self.store.seen_models():
                self.sightings.seed(model)
        except Exception:
            logger.warning("llm seen models lookup failed", exc_info=True)

    def _no_previous(self, settings: TaskSettings) -> None:
        wanted = settings.fallback_model
        asks_previous = previous_line(wanted) is not None or (
            wanted == "auto" and (alias_line(settings.model) is not None or "claude-" in settings.model)
        )
        if asks_previous and settings.model not in self._reported_no_previous:
            self._reported_no_previous.add(settings.model)
            logger.warning("找不到上一版, 不用备用型号", model=settings.model)

    def route(
        self,
        config: NfoImportConfig,
        task: LlmTask,
        *,
        stage: PaceKey,
        proxy: str | None = None,
        timeout: float = 180.0,
        limiter: AsyncLimiter | None = None,
    ) -> TaskRoute:
        """这项任务的主用与备用. 不联网; 没有密钥的接口任务得到一条不发请求的路."""
        settings = task_settings(config, task)
        if not usable(config, task):
            return TaskRoute(task, UnusableSide(settings.model), store=self.store)
        if settings.provider is NfoLlmProvider.CLAUDE_CLI:
            return self._cli_route(config, task, settings, stage=stage)
        limiter = limiter or AsyncLimiter(1, 1 / config.rate_limit)
        return self._http_route(config, task, settings, stage=stage, proxy=proxy, timeout=timeout, limiter=limiter)

    def _cli_route(
        self, config: NfoImportConfig, task: LlmTask, settings: TaskSettings, *, stage: PaceKey
    ) -> TaskRoute:
        client = self.client(config)

        async def plan() -> BackupPlan | None:
            await self._seed()
            planned = plan_backup(settings.model, settings.fallback_model, self.sightings)
            if planned is None or planned.model is None:
                if settings.fallback_model:
                    self._no_previous(settings)
                return None
            return planned

        def backup_side(planned: BackupPlan) -> CliSide:
            assert planned.model is not None
            return CliSide(
                client,
                stage=stage,
                name=planned.name,
                signature=call_identity(config, NfoLlmProvider.CLAUDE_CLI, planned.model),
                model_arg=planned.model,
                sightings=self.sightings,
            )

        async def primary_args() -> tuple[str, str | None]:
            planned = await plan()
            model = settings.model
            if previous_line(model) is not None:
                model = concrete_model(model, self.sightings) or model
            return model, planned.model if planned is not None else None

        primary = CliSide(
            client,
            stage=stage,
            name=settings.model,
            signature=call_identity(config, NfoLlmProvider.CLAUDE_CLI, settings.model),
            args=primary_args,
            sightings=self.sightings,
        )

        async def backup() -> Backup | None:
            planned = await plan()
            if planned is None:
                return None
            side = backup_side(planned)

            async def ready() -> Side | None:
                return side

            return Backup(planned, side.signature, ready)

        return TaskRoute(
            task,
            primary,
            backup=backup,
            unavailable=self.unavailable,
            skip_minutes=config.fallback_skip_minutes,
            store=self.store,
        )

    def _http_route(
        self,
        config: NfoImportConfig,
        task: LlmTask,
        settings: TaskSettings,
        *,
        stage: PaceKey,
        proxy: str | None,
        timeout: float,
        limiter: AsyncLimiter,
    ) -> TaskRoute:
        http_client = llm_http_client(config.base_url, proxy=proxy, timeout=timeout)  # (fork) 本机模型不走代理
        local = is_local_service(config.base_url)

        def build(name: str, previous_of: str | None = None) -> Model:
            return build_model(
                config.api_type,
                base_url=config.base_url,
                api_key=config.api_key,
                model=name,
                http_client=http_client,
                catalog=self.catalog,
                previous_of=previous_of,
            )

        def side(model: Model, name: str, identity: str) -> HttpSide:
            return HttpSide(
                model,
                limiter,
                stage=stage,
                name=name,
                signature=call_identity(config, NfoLlmProvider.API, identity),
                local_service=local,
                sightings=self.sightings,
            )

        primary_name = settings.model
        if config.api_type is not ApiType.ANTHROPIC and previous_line(primary_name) is not None:
            primary_name = concrete_model(primary_name, self.sightings) or primary_name
        primary = side(build(primary_name), settings.model, settings.model)

        async def backup() -> Backup | None:
            await self._seed()
            planned = plan_backup(settings.model, settings.fallback_model, self.sightings)
            if planned is None:
                if settings.fallback_model:
                    self._no_previous(settings)
                return None
            anthropic = config.api_type is ApiType.ANTHROPIC
            if not anthropic and planned.model is None:
                self._no_previous(settings)
                return None
            lookup = call_identity(config, NfoLlmProvider.API, planned.model) if planned.model is not None else None

            async def ready() -> Side | None:
                name = planned.name if anthropic else planned.model
                assert name is not None
                model = build(name, planned.previous_of)
                if isinstance(model, PreviousClaudeModel) and await model.resolve() is None:
                    self._no_previous(settings)
                    return None
                return side(model, planned.name, model.model_name)

            return Backup(planned, lookup, ready)

        return TaskRoute(
            task,
            primary,
            backup=backup,
            unavailable=self.unavailable,
            skip_minutes=config.fallback_skip_minutes,
            store=self.store,
            http_client=http_client,
        )
