"""(fork) 大模型备用型号: 主用型号拒答或出错时, 用同样的提示词问备用型号一次.

这里只有判定与数据结构, 不发请求 (请求由调用方给的回调发, 离线重算的闸门也在回调里过):

- **原因归类**: 本机 CLI 的失败类别、接口异常、接口答复的 ``finish_reason``、各任务自己的「答复能不能用」都归到
  ``FailureCause``; ``FailureCause.switches`` 是换不换备用, ``immediate`` 是换之前不做同型号重试.
- **备用型号**: ``plan_backup`` 按主用与备用两项设置算出用哪个 (``auto`` = 同一档的上一版), ``ModelSightings`` 记着
  「这一档现在最新是哪个」.
- **问法**: ``ask_with_backup`` 把同一份 system / user 原样交给两个回调: 重试像第一次问一样, 不带上一次的回答.
  备用只问一次, 它也失败就由调用方走原来的退路.
- **记录**: ``FallbackEvent`` 与任务级收集器 ``collect_fallbacks`` / ``record_call``.
"""

from __future__ import annotations

import re
import time
from collections.abc import Awaitable, Callable, Generator
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from enum import StrEnum

import structlog
from pydantic_ai.exceptions import ContentFilterError, ModelContextWindowExceededError, ModelQuotaExceededError
from pydantic_ai.messages import ModelResponse

from ..enums import QUOTA_COOLDOWN_FAILURE, QUOTA_EXHAUSTED_FAILURE
from ..utils.claude_models import (
    KNOWN_VERSIONS,
    alias_line,
    newest_version,
    previous_line,
    previous_version,
    version_of,
)
from .failures import TranslationFailureKind, classify_exception, endpoint_category
from .latest_model import KNOWN_LATEST
from .offline import ModelCallSkipped

logger = structlog.get_logger()

AUTO_FALLBACK = "auto"
"""备用型号设置的默认值: 主用同一档的上一版; 主用不是 Claude 时等于不用备用. 空字符串 = 不用备用."""


# ── 原因 ──────────────────────────────────────────────────────────────────────


class FailureCause(StrEnum):
    """一次请求为什么没拿到可用的答复. 模型正常回答「拿不准」不是失败, 没有对应的值."""

    REFUSAL = "拒答"
    """正文里明确拒答, 或接口分类器拒答 (``finish_reason = content_filter``)."""
    BLOCKED = "内容审核拦截"
    MODEL_UNAVAILABLE = "型号不可用"
    OVERLOADED = "过载"
    SERVER_ERROR = "服务端错误"
    HTTP_ERROR = "接口返回错误"
    TIMEOUT = "超时"
    UNPARSABLE = "答复无法解析"
    EMPTY = "空结果"
    TRUNCATED = "输出被截断"
    INCOMPLETE = "没答全"
    BAD_TRANSLATION = "译文不合格"
    CLI_ERROR = "CLI 出错"
    OTHER = "接口异常"
    # 以下不换备用: 换型号解决不了, 或会让情况更糟.
    QUOTA = "额度到顶"
    """订阅额度到顶 / 冷却中, 或接口账户余额、额度用完."""
    RATE_LIMITED = "限流"
    UNREACHABLE = "连不上接口"
    CLI_UNAVAILABLE = "无法运行 claude"
    AUTH = "密钥或登录被拒"
    TOO_LARGE = "请求过大"
    OFFLINE = "离线重算不调用模型"
    REASONING_EXTRACTION = "拒答 (要改提示词)"
    """拒答类别 ``reasoning_extraction``: 换型号没用, 而重试必须原样问."""
    LOCAL_MODEL_MISSING = "本机模型不存在"
    """本机翻译服务上还没有这个模型: 等它起来, 不换 (E-15)."""

    @property
    def switches(self) -> bool:
        """换不换备用型号."""
        return self not in _KEEP_PRIMARY

    @property
    def immediate(self) -> bool:
        """同型号再问多半一样: 跳过同型号重试, 直接换备用."""
        return self in (FailureCause.REFUSAL, FailureCause.BLOCKED, FailureCause.MODEL_UNAVAILABLE)


_KEEP_PRIMARY = frozenset(
    {
        FailureCause.QUOTA,
        FailureCause.RATE_LIMITED,
        FailureCause.UNREACHABLE,
        FailureCause.CLI_UNAVAILABLE,
        FailureCause.AUTH,
        FailureCause.TOO_LARGE,
        FailureCause.OFFLINE,
        FailureCause.REASONING_EXTRACTION,
        FailureCause.LOCAL_MODEL_MISSING,
    }
)


@dataclass(frozen=True)
class Failure:
    cause: FailureCause
    label: str
    """写进记录与裁决理由的短词 (不带原始报错). CLI 与接口的失败沿用原来的类别写法, 按全等判断理由的代码不受影响."""
    status: int | None = None
    refusal_category: str | None = None

    @classmethod
    def of(cls, cause: FailureCause, label: str = "") -> Failure:
        return cls(cause, label or str(cause))


# 本机 CLI 客户端 (``claude_cli.py``) 给出的失败类别.
CLI_TIMEOUT = "超时"
CLI_BLOCKED = "内容审核拦截"
CLI_EMPTY = "空结果"
CLI_NO_RESULT = "CLI 没有返回结果"
CLI_CANNOT_RUN = "无法运行 claude"
CLI_NOT_FOUND = "找不到 claude"
CLI_MODEL_UNAVAILABLE = "型号不可用"
CLI_OVERLOADED = "过载"
CLI_RATE_LIMITED = "接口限流"
CLI_AUTH = "登录或密钥被拒"
CLI_UNREACHABLE = "连不上接口"
CLI_TOO_LARGE = "请求过大"
OFFLINE_FAILURE = "离线重算不调用模型"

_CLI_CAUSES: dict[str, FailureCause] = {
    QUOTA_COOLDOWN_FAILURE: FailureCause.QUOTA,
    QUOTA_EXHAUSTED_FAILURE: FailureCause.QUOTA,
    CLI_TIMEOUT: FailureCause.TIMEOUT,
    CLI_BLOCKED: FailureCause.BLOCKED,
    CLI_EMPTY: FailureCause.EMPTY,
    CLI_CANNOT_RUN: FailureCause.CLI_UNAVAILABLE,
    CLI_NOT_FOUND: FailureCause.CLI_UNAVAILABLE,
    CLI_MODEL_UNAVAILABLE: FailureCause.MODEL_UNAVAILABLE,
    CLI_OVERLOADED: FailureCause.OVERLOADED,
    CLI_RATE_LIMITED: FailureCause.RATE_LIMITED,
    CLI_AUTH: FailureCause.AUTH,
    CLI_UNREACHABLE: FailureCause.UNREACHABLE,
    CLI_TOO_LARGE: FailureCause.TOO_LARGE,
    OFFLINE_FAILURE: FailureCause.OFFLINE,
}


def classify_cli_failure(failure: str) -> Failure | None:
    """CLI 客户端的失败类别 → 原因; 空 (成功) 返回 None. 认不出的类别 (含「CLI 退出码 N」) 当 CLI 出错, 换备用."""
    if not failure:
        return None
    return Failure(_CLI_CAUSES.get(failure, FailureCause.CLI_ERROR), failure)


# 顺序即优先级. Claude Code 的报错文字没有公开约定, 认不出的照旧算「CLI 退出码 N」.
_CLI_ERROR_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    (
        CLI_MODEL_UNAVAILABLE,
        re.compile(r"issue with the selected model|model_not_found|not_found_error[^\n]{0,80}\bmodel\b|api error: 404"),
    ),
    (CLI_OVERLOADED, re.compile(r"overloaded_error|api error: 529")),
    (CLI_RATE_LIMITED, re.compile(r"rate_limit_error|api error: 429")),
    (CLI_AUTH, re.compile(r"authentication_error|permission_error|api error: 40[13]\b|please run /login")),
    (CLI_TOO_LARGE, re.compile(r"request_too_large|prompt is too long|api error: 413")),
    (CLI_UNREACHABLE, re.compile(r"\bconnection error\b|econnrefused|enotfound|unable to connect")),
)


def cli_error_category(detail: str) -> str | None:
    """从 CLI 的报错文字认出类别 (``CLI_*``); 认不出返回 None. 额度到顶与内容审核拦截由客户端先认, 不在这里."""
    lowered = detail.lower()
    return next((category for category, pattern in _CLI_ERROR_PATTERNS if pattern.search(lowered)), None)


def is_local_service(base_url: str | None) -> bool:
    """接口地址指向本机 (本机翻译服务): 它的 404 是模型还没起来, 不换备用."""
    return endpoint_category(base_url).startswith("loopback")


def classify_error(exc: BaseException, *, local_service: bool = False) -> Failure:
    """接口请求抛出的异常 → 原因."""
    if isinstance(exc, ModelCallSkipped):
        return Failure.of(FailureCause.OFFLINE)
    if isinstance(exc, ContentFilterError):
        return Failure.of(FailureCause.REFUSAL)
    if isinstance(exc, ModelContextWindowExceededError):
        return Failure.of(FailureCause.TOO_LARGE)
    if isinstance(exc, ModelQuotaExceededError):
        return Failure.of(FailureCause.QUOTA)
    kind, status = classify_exception(exc)
    if kind is TranslationFailureKind.TIMEOUT:
        return Failure.of(FailureCause.TIMEOUT)
    if kind is TranslationFailureKind.UNREACHABLE:
        return Failure.of(FailureCause.UNREACHABLE)
    if status is None:
        return Failure.of(FailureCause.OTHER)
    label = f"接口返回 {status}"
    match status:
        case 400 if "safeguard" in str(exc).lower():
            return Failure(FailureCause.BLOCKED, str(FailureCause.BLOCKED), status)
        case 401 | 403:
            cause = FailureCause.AUTH
        case 402:
            cause = FailureCause.QUOTA
        case 404:
            cause = FailureCause.LOCAL_MODEL_MISSING if local_service else FailureCause.MODEL_UNAVAILABLE
        case 408:
            return Failure(FailureCause.TIMEOUT, str(FailureCause.TIMEOUT), status)
        case 413:
            cause = FailureCause.TOO_LARGE
        case 429:
            cause = FailureCause.RATE_LIMITED
        case 529:
            cause = FailureCause.OVERLOADED
        case _:
            cause = FailureCause.SERVER_ERROR if status >= 500 else FailureCause.HTTP_ERROR
    return Failure(cause, label, status)


def refusal_category(response: ModelResponse) -> str | None:
    """接口分类器拒答的类别 (只有接口方式看得到)."""
    value = (response.provider_details or {}).get("refusal_category")
    return value if isinstance(value, str) else None


# ── 一次作答 ──────────────────────────────────────────────────────────────────

AnswerCheck = Callable[[str], FailureCause | None]
"""各任务的「答复可用吗」: 可用返回 None, 否则返回 ``REFUSAL`` / ``UNPARSABLE`` / ``INCOMPLETE`` / ``BAD_TRANSLATION``."""


@dataclass(frozen=True)
class Attempt:
    """问一个型号 (含它自己的同型号重试) 的结果. ``failure`` 为 None 即可用."""

    text: str | None = None
    model: str | None = None
    """实际作答的型号; 读不到为 None."""
    failure: Failure | None = None


def _judge(text: str, check: AnswerCheck | None) -> Failure | None:
    cause = check(text) if check is not None else None
    return Failure.of(cause) if cause is not None else None


def attempt_from_response(response: ModelResponse, check: AnswerCheck | None = None) -> Attempt:
    """接口的一次答复: 先看分类器拒答, 再看空与截断, 最后交给任务自己判."""
    text, model = response.text or None, response.model_name
    if response.finish_reason == "content_filter":
        category = refusal_category(response)
        cause = FailureCause.REASONING_EXTRACTION if category == "reasoning_extraction" else FailureCause.REFUSAL
        return Attempt(text, model, Failure(cause, str(FailureCause.REFUSAL), refusal_category=category))
    truncated = response.finish_reason == "length"
    if text is None or not text.strip():
        return Attempt(text, model, Failure.of(FailureCause.TRUNCATED if truncated else FailureCause.EMPTY))
    judged = _judge(text, check)
    if truncated and (judged is None or judged.cause is not FailureCause.REFUSAL):
        judged = Failure.of(FailureCause.TRUNCATED)
    return Attempt(text, model, judged)


def attempt_from_cli(text: str | None, model: str | None, failure: str, check: AnswerCheck | None = None) -> Attempt:
    """CLI 客户端的一次答复 (``CliAnswer`` 的三个字段)."""
    if text is None:
        return Attempt(None, model, classify_cli_failure(failure or CLI_NO_RESULT))
    if not text.strip():
        return Attempt(text, model, Failure.of(FailureCause.EMPTY))
    return Attempt(text, model, _judge(text, check))


# ── 主用 → 备用 ──────────────────────────────────────────────────────────────

Ask = Callable[[str, str], Awaitable[Attempt]]
"""``(system, user) -> Attempt``: 单轮请求一个型号."""


@dataclass(frozen=True)
class Outcome:
    primary: Attempt
    backup: Attempt | None = None
    """没问备用时为 None."""

    @property
    def answer(self) -> Attempt:
        """问过备用就是备用那次 (它也失败时, 失败理由照备用的), 否则主用那次."""
        return self.backup if self.backup is not None else self.primary


async def ask_with_backup(
    system: str,
    user: str,
    *,
    primary: Ask,
    backup: Ask | None = None,
    skip: Failure | None = None,
    switch: Callable[[FailureCause], bool] | None = None,
) -> Outcome:
    """问主用; 原因属于该换的就把同一份 ``system`` / ``user`` 交给备用问一次.

    ``skip``: 主用刚确认过不可用 (``UnavailableModels.failure``), 有备用时不再问主用.
    ``switch``: 在 ``FailureCause.switches`` 之外再限定哪些原因才换.
    """
    if skip is not None and backup is not None:
        first = Attempt(failure=skip)
    else:
        first = await primary(system, user)
    if backup is None or first.failure is None or not first.failure.cause.switches:
        return Outcome(first)
    if switch is not None and not switch(first.failure.cause):
        return Outcome(first)
    return Outcome(first, await backup(system, user))


class UnavailableModels:
    """型号「不存在 / 下线」后的一段时间里不再问它 (设置 ``fallback_skip_minutes``)."""

    def __init__(self, clock: Callable[[], float] = time.monotonic) -> None:
        self._clock = clock
        self._until: dict[str, tuple[float, Failure]] = {}

    def mark(self, model: str, failure: Failure, minutes: int) -> None:
        """只记 ``MODEL_UNAVAILABLE``; ``minutes`` 为 0 时不记."""
        if failure.cause is FailureCause.MODEL_UNAVAILABLE and minutes > 0:
            self._until[model] = (self._clock() + minutes * 60, failure)

    def failure(self, model: str) -> Failure | None:
        """还在时间内时返回当时的失败."""
        entry = self._until.get(model)
        if entry is None:
            return None
        if self._clock() >= entry[0]:
            del self._until[model]
            return None
        return entry[1]


# ── 备用用哪个型号 ────────────────────────────────────────────────────────────


class ModelSightings:
    """进程内记着各档见过的型号, 用来回答「这一档现在最新是哪个」(本机 CLI 查不了型号列表)."""

    def __init__(self) -> None:
        self._seen: set[str] = set()
        self._current: dict[str, str] = {}

    def seed(self, model: str) -> None:
        """进程刚起时喂留存里见过的型号: 只会让「现在最新」变新, 不会因为以前固定用旧版而变旧."""
        if version_of(model) is not None:
            self._seen.add(model)

    def note(self, requested: str, answered: str | None, *, via_fallback: bool = False) -> None:
        """记一次作答. 只有按「最新」问 (且不是 Claude Code 自己换了备用) 时的作答才代表现在最新的型号."""
        if answered is None or (version := version_of(answered)) is None:
            return
        self._seen.add(answered)
        if not via_fallback and alias_line(requested) == version[0]:
            self._current[version[0]] = answered

    def current(self, line: str) -> str:
        if (noted := self._current.get(line)) is not None:
            return noted
        return newest_version(line, (KNOWN_LATEST[line], *self._seen)) or KNOWN_LATEST[line]

    def candidates(self, line: str) -> tuple[str, ...]:
        return (*KNOWN_VERSIONS[line], *self._seen)


def concrete_model(name: str, sightings: ModelSightings, *, previous_of: str | None = None) -> str | None:
    """把「最新 / 上一版」写法换成具体型号 (本机 CLI 与非 Anthropic 接口发请求用); 别的原样返回.
    空、或没有更低的版本时返回 None."""
    if (line := alias_line(name)) is not None:
        return sightings.current(line)
    if (line := previous_line(name)) is not None:
        return previous_version(previous_of or sightings.current(line), sightings.candidates(line))
    return name.strip() or None


@dataclass(frozen=True)
class BackupPlan:
    name: str
    """备用设置的写法: 具体型号, 或 ``claude-<档>-latest`` / ``claude-<档>-previous`` (交给 ``build_model``)."""
    model: str | None
    """按已知版本换算出的具体型号. None = 已知版本里没有更低的: 本机 CLI 就是没有备用;
    Anthropic 接口还要看型号列表 (``PreviousClaudeModel.resolve``)."""
    previous_of: str | None = None
    """``-previous`` 要比它旧的型号 (主用写的是同一档的具体型号时); None = 比该档最新版旧."""


def plan_backup(primary: str, fallback: str, sightings: ModelSightings) -> BackupPlan | None:
    """按主用与备用两项设置算备用; 不用备用、主用不是 Claude 却写 ``auto``、或和主用是同一个型号时返回 None."""
    primary, fallback = primary.strip(), fallback.strip()
    if not fallback:
        return None
    version = version_of(primary)
    previous_of: str | None = None
    if fallback.lower() == AUTO_FALLBACK:
        line = version[0] if version is not None else alias_line(primary)
        if line is None:
            return None
        name = f"claude-{line}-previous"
        previous_of = primary if version is not None else None
    elif (line := previous_line(fallback)) is not None:
        name = fallback.lower()
        previous_of = primary if version is not None and version[0] == line else None
    else:
        name = fallback
    model = concrete_model(name, sightings, previous_of=previous_of)
    if name == primary or (model is not None and model == concrete_model(primary, sightings)):
        return None
    return BackupPlan(name, model, previous_of)


# ── 记录 ─────────────────────────────────────────────────────────────────────


@dataclass(frozen=True)
class FallbackEvent:
    """一次调用的型号记录 (走了备用的调用; 别处没记型号的任务每次调用也记一条)."""

    task: str
    """任务名 (裁决类的任务键, 或 ``translate:<字段>``)."""
    subject: str
    """番号或标签."""
    primary: str
    """主用设置名."""
    primary_model: str | None = None
    failure: Failure | None = None
    """主用那次的失败; None = 主用答的."""
    backup: str = ""
    """备用设置名; 没走备用时为空."""
    backup_model: str | None = None
    backup_failure: Failure | None = None
    ruling_id: int | None = None
    by_cli: bool = False
    """是 Claude Code 自己换的 (``--fallback-model``)."""

    @property
    def switched(self) -> bool:
        return bool(self.backup)

    @property
    def rescued(self) -> bool:
        return self.switched and self.backup_failure is None


@dataclass
class FallbackRecorder:
    events: list[FallbackEvent] = field(default_factory=list)
    outer: FallbackRecorder | None = None
    """套在外面的收集器: 里层收到的同时记给外层 (任务级计数不被处理器自己的收集器截走)."""

    @property
    def switched(self) -> int:
        return sum(e.switched for e in self.events)

    @property
    def rescued(self) -> int:
        return sum(e.rescued for e in self.events)

    def summary(self) -> str:
        """任务结果里的一句; 没走过备用时为空."""
        return f"改用备用型号 {self.switched} 次（备用答出 {self.rescued} 次）" if self.switched else ""


_collector: ContextVar[FallbackRecorder | None] = ContextVar("llm_fallbacks", default=None)


@contextmanager
def collect_fallbacks() -> Generator[FallbackRecorder]:
    """开一个收集器; 块内 (含其派生的并发任务) 的 ``record_call`` 都进这个对象, 也进套在外面的收集器."""
    recorder = FallbackRecorder(outer=_collector.get())
    token = _collector.set(recorder)
    try:
        yield recorder
    finally:
        _collector.reset(token)


def record_call(event: FallbackEvent) -> None:
    """走了备用的记一条日志 (不含提示词); 有收集器时放进去."""
    if event.switched:
        logger.info(
            "llm fallback used",
            task=event.task,
            primary=event.primary,
            backup=event.backup,
            reason=event.failure.label if event.failure else None,
            ok=event.rescued,
        )
    recorder = _collector.get()
    while recorder is not None:
        recorder.events.append(event)
        recorder = recorder.outer
